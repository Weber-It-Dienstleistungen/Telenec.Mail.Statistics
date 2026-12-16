#!/usr/bin/env python3
"""
Telenec Mail Statistics – Postfix/Plesk Mailverkehrs-Collector (Sprint 36.1).

Sicherer Erststart: ausschließlich lesende Diagnose, kein Snapshot.
Snapshot-Schreiben nur nach ausdrücklicher Freigabe mit --write --output.

Zählregeln:
* Ausgehend: pro Postfix-Queue-ID genau eine durch SASL authentifizierte
  und durch qmgr bestätigte Einlieferung (nicht pro SMTP-Empfänger).
* Eingehend: pro (Queue-ID, Empfängerpostfach) genau eine erfolgreiche
  Postfix pipe-Zustellung über den Plesk-Transport plesk_virtual.
* Weder bloße Verbindungsversuche noch status=deferred/bounced zählen.
* systemlokale pickup-Einlieferungen werden diagnostisch erfasst, aber
  nicht als authentifizierte Benutzeraccounts ausgewiesen.

Diese Werte sind eine klar definierte, nicht zwingend vollständige
Sicht des Postfix-Verkehrs. Ein Content-Filter mit erneuter Einlieferung,
andere Annahmepfade und vertrauenswürdige nicht-SASL-Relays sind vor
der produktiven Freigabe separat zu bewerten.
"""

from __future__ import annotations

import argparse
import collections
import datetime as dt
import gzip
import grp
import json
import os
from pathlib import Path
import re
import sys
import tempfile
from zoneinfo import ZoneInfo


UTC = dt.timezone.utc
SYSLOG_TIME = re.compile(
    r"^(?P<stamp>[A-Z][a-z]{2}\s+\d{1,2}\s+\d\d:\d\d:\d\d)\s"
)
ISO_TIME = re.compile(
    r"^(?P<stamp>\d{4}-\d\d-\d\d[T ]\d\d:\d\d:\d\d"
    r"(?:\.\d+)?(?:Z|[+-]\d\d:?\d\d)?)\s"
)
POSTFIX = re.compile(
    r"postfix/(?P<process>[a-z0-9_]+)\[\d+\]:\s+"
    r"(?P<queue>[A-Za-z0-9]+):\s+(?P<details>.*)"
)
SMTPD_PID = re.compile(
    r"postfix/smtpd\[(?P<pid>\d+)\]:\s+(?P<details>.*)"
)
DATA_COMMANDS = re.compile(r"(?:^|\s)data=(?P<ok>\d+)/(?P<total>\d+)(?:\s|$)")
SASL = re.compile(r"(?:^|[,\s])sasl_username=(?P<account>[^,\s]+)")
TO = re.compile(r"(?:^|[,\s])to=<(?P<account>[^>]*)>")
STATUS_SENT = re.compile(r"(?:^|[,\s])status=sent(?:[,\s]|$)")
PLESK_VIRTUAL = re.compile(r"(?:^|[,\s])relay=plesk_virtual(?:[,\s]|$)")
QMANAGER = re.compile(r"(?:^|[,\s])from=<[^>]*>,\s*size=\d+")
MAXIMUM_ACCOUNT_LENGTH = 254


def read_timestamp(line: str, reference: dt.datetime, tz: ZoneInfo):
    """RFC3164 syslog oder ISO-8601; UTC-Zeitpunkt, ohne Logtext preiszugeben."""
    iso = ISO_TIME.match(line)
    if iso:
        raw = iso.group("stamp")
        try:
            parsed = dt.datetime.fromisoformat(raw.replace("Z", "+00:00"))
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=tz)
            return parsed.astimezone(UTC)
        except ValueError:
            return None

    traditional = SYSLOG_TIME.match(line)
    if not traditional:
        return None

    try:
        partial = dt.datetime.strptime(
            traditional.group("stamp"), "%b %d %H:%M:%S"
        )
    except ValueError:
        return None

    # Logrotation und Jahreswechsel berücksichtigen: der nächstliegende
    # Zeitstempel gewinnt, ohne die Systemuhr zu verstellen.
    reference_local = reference.astimezone(tz)
    candidates = []
    for year in (reference_local.year - 1, reference_local.year,
                 reference_local.year + 1):
        try:
            candidate = partial.replace(year=year, tzinfo=tz)
            candidates.append(candidate.astimezone(UTC))
        except ValueError:
            continue

    return min(candidates, key=lambda value: abs(value - reference)) if candidates else None


def normalize_account(value: str):
    value = value.strip().strip("<>").lower()
    if (not value or len(value) > MAXIMUM_ACCOUNT_LENGTH
            or "@" not in value or "\r" in value or "\n" in value
            or " " in value):
        return None
    return value


def iter_log_paths(directory: Path, earliest: dt.datetime):
    """Nur relevante aktuelle und rotierte Dateien; keine beliebigen Dateien."""
    candidates = [
        directory / "maillog",
        directory / "maillog.processed",
        *sorted(directory.glob("maillog.processed.*.gz")),
    ]
    seen = set()

    for path in candidates:
        if path in seen:
            continue
        seen.add(path)

        try:
            stat = path.stat()
        except FileNotFoundError:
            continue

        if not path.is_file():
            continue

        # Eine rotierte Datei kann Ereignisse enthalten, deren Logzeit
        # vor ihrer Dateizeit liegt. Wir lassen 48 Stunden Reserve.
        if (path.name.endswith(".gz")
                and stat.st_mtime < (earliest - dt.timedelta(hours=48)).timestamp()):
            continue

        yield path


def iter_lines(path: Path):
    opener = gzip.open if path.name.endswith(".gz") else open
    with opener(path, "rt", encoding="utf-8", errors="replace") as stream:
        yield from stream


def hourly_index(time: dt.datetime, start: dt.datetime) -> int:
    return int((time - start).total_seconds() // 3600)


def is_strict_data_abort(
    queue_id: str,
    accepted_at: dt.datetime,
    process_ids: set[str],
    smtpd_sessions: dict[str, set[tuple[dt.datetime, str]]],
    smtpd_queue_events: dict[str, set[tuple[str, dt.datetime]]],
    maximum_delay: dt.timedelta,
) -> bool:
    """Only classify one-to-one SMTPD sessions with data=0/N as not queued.

    A PID is reused across connections. Require exactly one process,
    a prior explicit connect, a following explicit disconnect, no
    intervening connect/disconnect, and exactly ONE queue-tagged client
    event inside this bounded session. Equal-second boundaries are
    deliberately ambiguous and therefore excluded.
    """
    if len(process_ids) != 1:
        return False

    pid = next(iter(process_ids))
    events = smtpd_sessions.get(pid, set())
    connects = {t for t, kind in events if kind == "connect" and t < accepted_at}
    if not connects:
        return False
    started = max(connects)

    # If the process already closed after that connect and before
    # our queue line, the connect belongs to another session.
    if any(
        started <= t <= accepted_at and kind.startswith("disconnect")
        for t, kind in events
    ):
        return False

    future_connects = {
        t for t, kind in events
        if t > accepted_at and kind == "connect"
    }
    next_connect = min(future_connects) if future_connects else None

    endings = {
        (t, kind)
        for t, kind in events
        if t > accepted_at
        and kind.startswith("disconnect")
        and (next_connect is None or t < next_connect)
        and t - accepted_at <= maximum_delay
    }
    if len(endings) != 1:
        return False
    ended, ending_kind = next(iter(endings))
    if ending_kind != "disconnect_data_0_of_n":
        return False

    # Strictly reject a second connect inside the observed session,
    # a same-second connection boundary, or any other queue message.
    if any(
        started < t < ended and kind == "connect"
        for t, kind in events
    ):
        return False

    in_session = {
        (qid, t) for qid, t in smtpd_queue_events.get(pid, set())
        if started < t < ended
    }
    if in_session != {(queue_id, accepted_at)}:
        return False

    # Multiple queue-ID events exactly at the boundaries cannot be
    # ordered from RFC3164 seconds and make the session ambiguous.
    if any(
        t in (started, ended)
        for _qid, t in smtpd_queue_events.get(pid, set())
    ):
        return False

    return True


def analyze(directory: Path, clock: dt.datetime, timezone: ZoneInfo):
    # 24 stündliche Balken ab hh:00; der letzte Balken ist laufend
    # und daher noch nicht abgeschlossen.
    current_hour = clock.replace(minute=0, second=0, microsecond=0)
    start = current_hour - dt.timedelta(hours=23)
    end = current_hour + dt.timedelta(hours=1)
    observed_until = clock
    context_start = start - dt.timedelta(hours=3)

    # Die Queue-ID allein ist über rotierte Logdateien keine sichere
    # Ereignisidentitaet. Zeitpunkte pro Queue-ID separat sammeln und
    # spaeter den konkreten SMTP-Annahmevorgängen zuordnen.
    submissions = collections.defaultdict(set)
    queued = collections.defaultdict(set)
    milter_rejected = collections.defaultdict(set)
    # SMTPD disconnect lines are not queue-stamped. Keep only process
    # ID, time and coarse disconnect kind; never retain client IPs.
    smtpd_sessions = collections.defaultdict(set)
    smtpd_queue_events = collections.defaultdict(set)
    submission_processes = collections.defaultdict(set)
    pickups = {}
    deliveries = {}

    files = []
    parsed_lines = 0
    relevant_lines = 0
    sasl_events = 0
    sasl_client_events = 0
    sasl_other_events = 0
    accepted_sasl_queue_ids = set()
    qmgr_events = 0
    qmgr_matching_pattern = 0
    sasl_queue_ids = set()
    qmgr_queue_ids = set()
    earliest = None
    latest = None

    for path in iter_log_paths(directory, context_start):
        files.append(path.name)
        for line in iter_lines(path):
            if "postfix/" not in line:
                continue

            at = read_timestamp(line, clock, timezone)
            if at is None or at < context_start or at > observed_until:
                continue

            smtpd_line = SMTPD_PID.search(line)
            if smtpd_line:
                pid = smtpd_line.group("pid")
                details_for_session = smtpd_line.group("details")
                if details_for_session.startswith("connect from "):
                    smtpd_sessions[pid].add((at, "connect"))
                elif details_for_session.startswith("disconnect from "):
                    data_counts = DATA_COMMANDS.search(details_for_session)
                    if data_counts:
                        ok = int(data_counts.group("ok"))
                        attempted = int(data_counts.group("total"))
                        event_kind = (
                            "disconnect_data_0_of_n"
                            if ok == 0 and attempted > 0
                            else "disconnect_other"
                        )
                    else:
                        event_kind = "disconnect_no_data_field"
                    smtpd_sessions[pid].add((at, event_kind))

            match = POSTFIX.search(line)
            if match is None:
                continue

            parsed_lines += 1
            earliest = at if earliest is None else min(earliest, at)
            latest = at if latest is None else max(latest, at)

            qid = match.group("queue")
            process = match.group("process")
            details = match.group("details")

            # Identify *all* SMTPD queue-tagged client events for
            # session disambiguation, including non-SASL submissions.
            if process == "smtpd" and smtpd_line and details.startswith("client="):
                smtpd_queue_events[smtpd_line.group("pid")].add((qid, at))

            if process == "smtpd" and "sasl_username=" in details:
                sasl_events += 1
                sasl_queue_ids.add(qid)
                # Eine Queue-ID allein belegt keine angenommene Nachricht.
                # Nur SMTPD-Ereignisse in der Form "ID: client=...,
                # sasl_username=..." als Versandkandidaten betrachten.
                # Andere SASL-Meldungen werden ausschliesslich diagnostiziert.
                if details.startswith("client="):
                    sasl_client_events += 1
                    accepted_sasl_queue_ids.add(qid)
                    sasl = SASL.search(details)
                    if sasl:
                        account = normalize_account(sasl.group("account"))
                        if account is not None:
                            submissions[qid].add((at, account))
                            if smtpd_line:
                                submission_processes[(qid, at, account)].add(
                                    smtpd_line.group("pid")
                                )
                            relevant_lines += 1
                else:
                    sasl_other_events += 1

            elif process == "qmgr":
                qmgr_events += 1
                qmgr_queue_ids.add(qid)
                if QMANAGER.search(details):
                    qmgr_matching_pattern += 1
                    queued[qid].add(at)
                    relevant_lines += 1

            elif process == "cleanup" and details.startswith("milter-reject:"):
                # Der Milter hat die Nachricht vor der Queue-Uebergabe
                # explizit abgewiesen. Dies ist keine versendete Nachricht
                # und kein ungeklärtes Fehlen eines qmgr-Eintrags.
                milter_rejected[qid].add(at)
                relevant_lines += 1

            elif process == "pickup":
                previous = pickups.get(qid)
                if previous is None or at < previous:
                    pickups[qid] = at
                relevant_lines += 1

            elif (process == "pipe"
                  and STATUS_SENT.search(details)
                  and PLESK_VIRTUAL.search(details)):
                recipient_match = TO.search(details)
                if recipient_match:
                    recipient = normalize_account(
                        recipient_match.group("account")
                    )
                    if recipient is not None:
                        key = (qid, recipient)
                        previous = deliveries.get(key)
                        if previous is None or at < previous:
                            deliveries[key] = at
                        relevant_lines += 1

    hours = []
    for index in range(24):
        hour = start + dt.timedelta(hours=index)
        hours.append({
            "hourStartUtc": hour.isoformat().replace("+00:00", "Z"),
            "outgoing": 0,
            "incoming": 0,
        })

    senders = collections.Counter()
    recipients = collections.Counter()
    confirmed_outgoing = 0
    unconfirmed_submissions = 0
    rejected_submissions = 0
    strict_aborted_submissions = 0
    conflicting_rejections = 0
    all_submissions_in_window = 0

    # Eine Queue-ID kann in einem längeren Logfenster erneut auftreten.
    # Deshalb Ereignisse nur mit einer zeitlich passenden SMTP-Annahme
    # korrelieren. Die 15-Minuten-Frist ist konservativ: spaetere oder
    # mehrdeutige Ereignisse werden nicht stillschweigend als Versand
    # interpretiert. Ein naechstes Annahmeereignis derselben ID beendet
    # die Zuordnung zum vorigen Vorgang.
    correlation_window = dt.timedelta(minutes=15)
    # Auch ein neuer SMTPD-Client ohne auswertbares SASL-Konto
    # beendet die Zuordnung zur vorherigen Nutzung derselben Queue-ID.
    client_times = collections.defaultdict(set)
    for client_events in smtpd_queue_events.values():
        for client_id, client_at in client_events:
            if client_id in submissions:
                client_times[client_id].add(client_at)

    for qid, events in submissions.items():
        acceptances = sorted(events, key=lambda entry: (entry[0], entry[1]))
        qmgr_times = queued.get(qid, set())
        reject_times = milter_rejected.get(qid, set())

        for position, (at, account) in enumerate(acceptances):
            if at < start or at > observed_until:
                continue

            all_submissions_in_window += 1
            limit = min(at + correlation_window, end)
            if position + 1 < len(acceptances):
                limit = min(limit, acceptances[position + 1][0])

            for client_at in client_times[qid]:
                if at < client_at < limit:
                    limit = client_at

            queued_for_acceptance = any(
                at <= event_at < limit for event_at in qmgr_times
            )
            rejected_for_acceptance = any(
                at <= event_at < limit for event_at in reject_times
            )

            if queued_for_acceptance and rejected_for_acceptance:
                # Dieselbe Annahme kann hier nicht eindeutig als
                # abgewiesen oder in die Queue gestellt gelten.
                conflicting_rejections += 1
                continue

            if rejected_for_acceptance:
                rejected_submissions += 1
                continue

            if not queued_for_acceptance:
                # Two different SASL account identities for the same
                # queue ID and second cannot be disambiguated from
                # RFC3164 timestamps; keep both unresolved.
                same_second_accounts = {
                    candidate_account
                    for candidate_at, candidate_account in events
                    if candidate_at == at
                }

                # An unequivocal SMTPD DATA=0/N disconnect on
                # the SAME exclusive session is *not* a queued
                # message. Non-provable cases remain unresolved.
                if len(same_second_accounts) == 1 and is_strict_data_abort(
                    qid,
                    at,
                    submission_processes.get((qid, at, account), set()),
                    smtpd_sessions,
                    smtpd_queue_events,
                    correlation_window,
                ):
                    strict_aborted_submissions += 1
                else:
                    unconfirmed_submissions += 1
                continue

            index = hourly_index(at, start)
            if 0 <= index < 24:
                hours[index]["outgoing"] += 1
                senders[account] += 1
                confirmed_outgoing += 1

    confirmed_incoming = 0
    for (_qid, account), at in deliveries.items():
        if at < start:
            continue
        index = hourly_index(at, start)
        if 0 <= index < 24:
            hours[index]["incoming"] += 1
            recipients[account] += 1
            confirmed_incoming += 1

    pickups_in_window = sum(
        1 for qid, at in pickups.items()
        if start <= at < end and qid in queued
    )

    def ranking(counter):
        return [
            {"account": account, "count": count}
            for account, count in sorted(
                counter.items(), key=lambda item: (-item[1], item[0])
            )[:3]
        ]

    snapshot = {
        "generatedAtUtc": clock.isoformat().replace("+00:00", "Z"),
        "windowStartUtc": start.isoformat().replace("+00:00", "Z"),
        "windowEndUtc": end.isoformat().replace("+00:00", "Z"),
        "hours": hours,
        "topSenders": ranking(senders),
        "topRecipients": ranking(recipients),
    }

    diagnostics = {
        "files": files,
        "first_seen": earliest,
        "last_seen": latest,
        "parsed_lines": parsed_lines,
        "relevant_lines": relevant_lines,
        "outgoing": confirmed_outgoing,
        "incoming": confirmed_incoming,
        "unconfirmed_auth": unconfirmed_submissions,
        "strict_data_aborted_auth": strict_aborted_submissions,
        "milter_rejected_auth": rejected_submissions,
        "conflicting_milter_qmgr": conflicting_rejections,
        "submission_queue_ids": all_submissions_in_window,
        "milter_reject_queue_ids": len(milter_rejected),
        "correlation_window_minutes": 15,
        "sasl_events": sasl_events,
        "sasl_client_events": sasl_client_events,
        "sasl_other_events": sasl_other_events,
        "unique_sasl_queue_ids": len(sasl_queue_ids),
        "unique_accepted_sasl_queue_ids": len(accepted_sasl_queue_ids),
        "accepted_sasl_qmgr_overlap": len(accepted_sasl_queue_ids & set(queued)),
        "qmgr_events": qmgr_events,
        "unique_qmgr_queue_ids": len(qmgr_queue_ids),
        "qmgr_matching_pattern": qmgr_matching_pattern,
        "sasl_qmgr_overlap": len(sasl_queue_ids & qmgr_queue_ids),
        "sasl_queued_overlap": len(sasl_queue_ids & set(queued)),
        "local_pickup": pickups_in_window,
        "unique_senders": len(senders),
        "unique_recipients": len(recipients),
    }
    return snapshot, diagnostics


def atomic_write(output: Path, snapshot: dict, group: str | None):
    if not output.parent.is_dir():
        raise RuntimeError(
            "Das Ausgabe-Verzeichnis muss bereits existieren."
        )

    data = json.dumps(
        snapshot, ensure_ascii=False, separators=(",", ":")
    ).encode("utf-8")

    if len(data) > 256 * 1024:
        raise RuntimeError("Aggregierte Daten überschreiten 256 KiB.")

    fd, temp = tempfile.mkstemp(
        prefix=".mail-traffic-", suffix=".tmp", dir=output.parent
    )
    try:
        os.fchmod(fd, 0o600)
        if group is not None:
            os.fchown(fd, -1, grp.getgrnam(group).gr_gid)
            os.fchmod(fd, 0o640)

        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())

        os.replace(temp, output)
    except BaseException:
        try:
            os.unlink(temp)
        except FileNotFoundError:
            pass
        raise


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Postfix/Plesk: 24h-Mailverkehr aggregieren (standardmäßig nur Diagnose)"
    )
    parser.add_argument(
        "--log-dir", type=Path, default=Path("/var/log"),
        help="Verzeichnis mit maillog und maillog.processed*"
    )
    parser.add_argument(
        "--timezone", default="auto",
        help="Zeitzone von RFC3164-Logs; auto liest die Hostzeitzone. "
             "Mit --timezone UTC oder --timezone Europe/Berlin ueberschreiben."
    )
    parser.add_argument(
        "--write", action="store_true",
        help="Erst nach gesonderter Freigabe einen aggregierten Snapshot schreiben"
    )
    parser.add_argument(
        "--output", type=Path,
        help="Zieldatei für den aggregierten Snapshot (nur mit --write)"
    )
    parser.add_argument(
        "--group", help="Optionale Unix-Gruppe für die Datei (Dateirechte 0640)"
    )
    parser.add_argument(
        "--omit-account-rankings", action="store_true",
        help="Top-3-Accountnamen und -Zaehler im geschriebenen Snapshot leer lassen"
    )
    args = parser.parse_args()

    if args.write and args.output is None:
        parser.error("--write benötigt --output")
    if args.output and not args.write:
        parser.error("--output ist nur mit --write erlaubt")
    if args.group and not args.write:
        parser.error("--group ist nur mit --write erlaubt")
    if args.omit_account_rankings and not args.write:
        parser.error("--omit-account-rankings ist nur mit --write erlaubt")

    try:
        if args.timezone == "auto":
            # RFC3164-Syslog benutzt normalerweise die Host-Zeitzone.
            # Auf Ubuntu zuerst /etc/timezone, sonst /etc/localtime nutzen.
            timezone_file = Path("/etc/timezone")
            if timezone_file.is_file():
                zone_name = timezone_file.read_text(
                    encoding="utf-8"
                ).strip()
            else:
                localtime = str(Path("/etc/localtime").resolve())
                marker = "/zoneinfo/"
                if marker not in localtime:
                    raise RuntimeError(
                        "Log-Zeitzone nicht ermittelbar: --timezone setzen."
                    )
                zone_name = localtime.split(marker, 1)[1]
        else:
            zone_name = args.timezone

        zone = ZoneInfo(zone_name)
        now = dt.datetime.now(UTC)
        snapshot, diagnostic = analyze(args.log_dir, now, zone)

        print("=== Telenec Mailverkehr – Diagnose (ohne Accountnamen) ===")
        print("Log-Zeitzone:", zone_name)
        print("Zeitfenster (24 Stundenbloecke; aktuelle Stunde unvollstaendig):", snapshot["windowStartUtc"], "bis",
              snapshot["windowEndUtc"])
        print("Eingelesene Dateien:", ", ".join(diagnostic["files"]) or "keine")
        print("Postfix-Zeilen im erweiterten Zeitraum:", diagnostic["parsed_lines"])
        print("Ausgehende authentifizierte Einlieferungen:", diagnostic["outgoing"])
        print("Erfolgreiche Plesk-Postfachzustellungen:", diagnostic["incoming"])
        print("SASL-Queue-IDs mit Milter-Ablehnung (keine Einlieferung):",
              diagnostic["milter_rejected_auth"])
        print("Ungeklaerte SASL-Einlieferungen (ohne qmgr und Reject):",
              diagnostic["unconfirmed_auth"])
        print("Eindeutige SMTPD-Sitzungen ohne erfolgreiches DATA (keine Einlieferung):",
              diagnostic["strict_data_aborted_auth"])
        print("Zeitlich widerspruechliche Einlieferungen (qmgr und Milter-Reject):",
              diagnostic["conflicting_milter_qmgr"])
        print("Zeitliches Zuordnungsfenster (Minuten):",
              diagnostic["correlation_window_minutes"])
        print("SASL-Ereigniszeilen (erweiterter Zeitraum):",
              diagnostic["sasl_events"])
        print("Davon SMTP-Annahmeereignisse (client=):",
              diagnostic["sasl_client_events"])
        print("Andere SASL-Zeilen (nicht als Versand gezaehlt):",
              diagnostic["sasl_other_events"])
        print("Eindeutige Annahme-Queue-IDs:",
              diagnostic["unique_accepted_sasl_queue_ids"])
        print("Annahme-Queue-IDs mit qmgr-from/size:",
              diagnostic["accepted_sasl_qmgr_overlap"])
        print("Unterschiedliche SASL-Queue-IDs:",
              diagnostic["unique_sasl_queue_ids"])
        print("qmgr-Ereigniszeilen:", diagnostic["qmgr_events"])
        print("Unterschiedliche qmgr-Queue-IDs:",
              diagnostic["unique_qmgr_queue_ids"])
        print("qmgr-Zeilen mit erwartetem from/size-Muster:",
              diagnostic["qmgr_matching_pattern"])
        print("SASL-Queue-IDs auch in qmgr (beliebige Zeile):",
              diagnostic["sasl_qmgr_overlap"])
        print("SASL-Queue-IDs auch in qmgr-from/size:",
              diagnostic["sasl_queued_overlap"])
        print("Lokale Pickup-Einlieferungen, separat:", diagnostic["local_pickup"])
        print("Unterschiedliche Senderaccounts:", diagnostic["unique_senders"])
        print("Unterschiedliche Empfängeraccounts:", diagnostic["unique_recipients"])
        print("=== Stundenwerte (UTC, anonym) ===")
        for hour in snapshot["hours"]:
            print(hour["hourStartUtc"],
                  "ausgehend", hour["outgoing"],
                  "eingehend", hour["incoming"])

        if not diagnostic["files"] or not diagnostic["parsed_lines"]:
            print("FEHLER: Keine auswertbaren Postfix-Zeilen gefunden.", file=sys.stderr)
            return 2

        unresolved = diagnostic["unconfirmed_auth"]
        expected_accepted = diagnostic["outgoing"] + unresolved
        conflicting = diagnostic["conflicting_milter_qmgr"]

        if conflicting:
            print(
                "WARNUNG: Derselbe zeitliche SMTP-Annahmevorgang hat "
                "qmgr- und Milter-Reject-Ereignisse. Die Zuordnung muss "
                "vor einem Snapshot geklaert werden.",
                file=sys.stderr,
            )
            if args.write:
                return 2

        if unresolved:
            print(
                "HINWEIS: Einige SASL-Annahmeereignisse haben weder "
                "qmgr-Bestaetigung noch Milter-Ablehnung.",
                file=sys.stderr,
            )

        if expected_accepted and unresolved / expected_accepted > 0.20:
            print(
                "WARNUNG: Mehr als 20 % der nicht durch Milter abgewiesenen "
                "SASL-Einlieferungen sind ungeklaert. "
                "Snapshot-Schreiben bleibt gesperrt.",
                file=sys.stderr,
            )
            if args.write:
                return 2

        # Kein unvollständiger 24-Stunden-Bericht: dies ist nur ein
        # konservativer Plausibilitätscheck, kein Ersatz für Logrotation-Audit.
        first = diagnostic["first_seen"]
        start = dt.datetime.fromisoformat(
            snapshot["windowStartUtc"].replace("Z", "+00:00")
        )
        if first is None or first > start + dt.timedelta(minutes=15):
            print(
                "WARNUNG: Der Beginn des Zeitfensters wird durch die "
                "gefundenen Logs nicht hinreichend abgedeckt. "
                "Snapshot wird nicht freigegeben.",
                file=sys.stderr,
            )
            return 2

        if args.write:
            if args.omit_account_rankings:
                # Bei automatisch aktualisierten Verkehrskurven bleiben
                # personenbezogene Rankings absichtlich deaktiviert.
                # Die internen Aggregationen werden nicht auf Platte
                # geschrieben und die Stundenwerte bleiben unveraendert.
                snapshot["topSenders"] = []
                snapshot["topRecipients"] = []
            atomic_write(args.output, snapshot, args.group)
            print("Aggregierter Snapshot geschrieben:", args.output)
            if args.omit_account_rankings:
                print("Top-3-Accountdaten bewusst aus dem Snapshot entfernt.")
        else:
            print("Nur Diagnose: keine Datei geschrieben und kein Dienst geändert.")

        return 0
    except (OSError, RuntimeError, ValueError, KeyError) as exception:
        print("FEHLER:", exception, file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
