#!/usr/bin/env bash
# healthcheck.sh — thin host-side pinger for healthchecks.io.
# Usage: healthcheck.sh <check-name> — reads the ping URL from
# /srv/hl/secrets/hc-<name>.url (0600). Pings /fail on local probe failure.
# Runs via hl-healthcheck.timer every 5 min (nothing inside containers).
set -u
name="${1:?check name required}"
URL_FILE="/srv/hl/secrets/hc-$name.url"
[ -f "$URL_FILE" ] || exit 0
URL=$(tr -d "[:space:]" < "$URL_FILE")

ok=0
case "$name" in
  heartbeat)
    # dashboard answers on the serve target AND candles_1m wrote in the last 5 min.
    # candles_1m MAX(timestamp_ms) is the ground-truth feed-freshness signal —
    # a sampler writing staleness rows (feed_age_samples) does NOT count as up.
    # public access: https://bots-01.tail3cb15a.ts.net/ (tailnet only, root :443) —
    # probing the ts.net name from the host itself hairpins (000), so probe local
    code=$(curl -s -o /dev/null -w '%{http_code}' -m 5 http://127.0.0.1:8091/ 2>/dev/null || echo 000)
    DB="${HL_LIVE_DB:-${HL_DATA:-/srv/hl/data}/live/bot.db}"
    latest=$(timeout 5 sqlite3 "$DB" -readonly -cmd ".timeout 3000" "SELECT MAX(timestamp_ms) FROM candles_1m;" 2>/dev/null || echo 0)
    now_ms=$(( $(date +%s) * 1000 ))
    # strict fail-closed: only 200/302 count as healthy — a 500/403 error
    # page still answers TCP and must NOT silence the alert
    { [ "$code" = "200" ] || [ "$code" = "302" ]; }     && [ $(( now_ms - ${latest:-0} )) -lt 300000 ] && ok=1 ;;
  boros)
    # boros-shadow container alive after the :05 pass
    docker inspect -f '{{.State.Running}}' hl-boros-shadow 2>/dev/null | grep -q true && ok=1 ;;
  egress)
    # canary: real TCP connect from inside the main container to the HL API.
    # Catches kernel-level egress death (e.g. net.ipv4.ip_forward=0) that
    # host-side probes and container-alive checks cannot see.
    docker exec hl-paper python -c \
      "import socket; s = socket.create_connection(('api.hyperliquid.xyz', 443), 5); s.close()" \
      >/dev/null 2>&1 && ok=1 ;;
  resmom)
    # resmom-shadow: container alive AND ledger heartbeat < 2h old
    DB="${HL_RESMOM_DB:-/srv/hl/data/research/resmom_shadow.db}"
    hb=$(timeout 5 sqlite3 "$DB" -readonly -cmd ".timeout 3000" "SELECT v FROM resmom_meta WHERE k='hb_ts_ms'" 2>/dev/null || echo 0)
    now_ms=$(( $(date +%s) * 1000 ))
    docker inspect -f '{{.State.Running}}' hl-resmom-shadow 2>/dev/null | grep -q true \
      && [ $(( now_ms - ${hb:-0} )) -lt 7200000 ] && ok=1 ;;
  latency)
    # latency-probe: container alive AND collector heartbeat < 2h old
    DB="${HL_LATENCY_DB:-/srv/hl/data/research/latency_probe.db}"
    hb=$(timeout 5 sqlite3 "$DB" -readonly -cmd ".timeout 3000" "SELECT v FROM probe_meta WHERE k='hb_ts_ms'" 2>/dev/null || echo 0)
    now_ms=$(( $(date +%s) * 1000 ))
    docker inspect -f '{{.State.Running}}' hl-latency-probe 2>/dev/null | grep -q true \
      && [ $(( now_ms - ${hb:-0} )) -lt 7200000 ] && ok=1 ;;
  lf-recorder)
    # lf-recorder: container alive AND a snapshot_cycles row in the last 30 min
    # (snapshot cadence is 10 min — 30 min covers one full missed cycle)
    DB="${HL_LF_RECORDER_DB:-/srv/hl/data/liquidatefun/recorder.db}"
    latest=$(timeout 5 sqlite3 "$DB" -readonly -cmd ".timeout 3000" "SELECT MAX(ts_fetch_ms) FROM snapshot_cycles" 2>/dev/null || echo 0)
    now_ms=$(( $(date +%s) * 1000 ))
    docker inspect -f '{{.State.Running}}' hl-lf-recorder 2>/dev/null | grep -q true       && [ $(( now_ms - ${latest:-0} )) -lt 1800000 ] && ok=1 ;;
  lf-paper)
    # lf-paper (M1–M3): container alive AND a decision row in the last 30 min
    # — decisions are written every 5-min cycle even when dry/no-signal,
    # so a silent daemon is indistinguishable from a dead one here.
    DB="${HL_LF_PAPER_DB:-/srv/hl/data/liquidatefun/paper.db}"
    latest=$(timeout 5 sqlite3 "$DB" -readonly -cmd ".timeout 3000" "SELECT MAX(ts_ms) FROM lf_decisions WHERE model IN ('M1','M2','M3')" 2>/dev/null || echo 0)
    now_ms=$(( $(date +%s) * 1000 ))
    docker inspect -f '{{.State.Running}}' hl-lf-paper 2>/dev/null | grep -q true       && [ $(( now_ms - ${latest:-0} )) -lt 1800000 ] && ok=1 ;;
  lf-agent)
    # lf-agent (M4): 15-minute decision cadence — 45 min covers two misses
    DB="${HL_LF_PAPER_DB:-/srv/hl/data/liquidatefun/paper.db}"
    latest=$(timeout 5 sqlite3 "$DB" -readonly -cmd ".timeout 3000" "SELECT MAX(ts_ms) FROM lf_decisions WHERE model='M4'" 2>/dev/null || echo 0)
    now_ms=$(( $(date +%s) * 1000 ))
    docker inspect -f '{{.State.Running}}' hl-lf-agent 2>/dev/null | grep -q true       && [ $(( now_ms - ${latest:-0} )) -lt 2700000 ] && ok=1 ;;
  lf-m5)
    # lf-m5: 5-minute trading-loop cycle, decisions recorded even with no
    # active spec (not_decided/no_spec rows)
    DB="${HL_LF_PAPER_DB:-/srv/hl/data/liquidatefun/paper.db}"
    latest=$(timeout 5 sqlite3 "$DB" -readonly -cmd ".timeout 3000" "SELECT MAX(ts_ms) FROM lf_decisions WHERE model='M5'" 2>/dev/null || echo 0)
    now_ms=$(( $(date +%s) * 1000 ))
    docker inspect -f '{{.State.Running}}' hl-lf-m5 2>/dev/null | grep -q true       && [ $(( now_ms - ${latest:-0} )) -lt 1800000 ] && ok=1 ;;
  carry-shadow)
    # carry-shadow: container alive AND ledger heartbeat_ms < 2h old
    DB="${HL_CARRY_DB:-/srv/hl/data/research/carry_shadow.db}"
    hb=$(timeout 5 sqlite3 "$DB" -readonly -cmd ".timeout 3000" "SELECT value FROM meta WHERE key='heartbeat_ms'" 2>/dev/null || echo 0)
    now_ms=$(( $(date +%s) * 1000 ))
    docker inspect -f '{{.State.Running}}' hl-carry-shadow 2>/dev/null | grep -q true       && [ $(( now_ms - ${hb:-0} )) -lt 7200000 ] && ok=1 ;;
  *)
    # fail-closed: an unknown/misspelled check name (stale URL file, renamed
    # service, typo in the timer) must surface as a failed ping — never as
    # silent green. ok stays 0.
    ok=0 ;;
esac

[ "$ok" = 1 ] && curl -fsS -m 10 --retry 2 "$URL" >/dev/null 2>&1 || curl -fsS -m 10 --retry 2 "$URL/fail" >/dev/null 2>&1 || true
exit 0
