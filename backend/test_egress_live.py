"""Live-Smoke-Test für den IP-Pinning-Egress-Transport (DNS-Rebinding/SSRF-Härtung).

OPT-IN: Läuft nur mit Umgebungsvariable JOBRADAR_EGRESS_LIVE=1, weil er ECHTES Netz +
TLS braucht. Die Offline-Suite (test_discovery_ats.py) mockt httpx vollständig und kann
den echten TLS-/SNI-/Cert-Pfad nicht beweisen — dieser Test schließt die Lücke und
sollte vor einem Merge des Egress-Plans laufen.

Beweist:
  (1) Ein normaler öffentlicher HTTPS-Host funktioniert durch den gehärteten Transport
      (Connect auf gepinnte IP, aber SNI/Cert für den Hostname -> TLS verifiziert).
  (2) Löst ein Host (gepatchte Auflösung) auf eine private IP, lehnt der Transport den
      Connect ab — kein interner Request (DNS-Rebinding/SSRF geblockt am Transport).

Start:  JOBRADAR_EGRESS_LIVE=1 python test_egress_live.py
"""
import asyncio
import os

import ats_router

PASS = 0
FAIL = 0


def check(cond, label):
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"[OK]   {label}")
    else:
        FAIL += 1
        print(f"[FAIL] {label}")


async def run_live() -> None:
    # (1) Positiv: echter HTTPS-Host durch den gehärteten Transport.
    client = ats_router.make_guarded_client()
    try:
        r = await client.get("https://example.com")
        check(r.status_code == 200 and len(r.text) > 0,
              f"positiv: https://example.com -> {r.status_code} (TLS/SNI/Cert ok)")
    except Exception as e:  # noqa: BLE001
        check(False, f"positiv: https://example.com fehlgeschlagen: {type(e).__name__}: {e}")
    finally:
        await client.aclose()

    # (2) Negativ: Host löst (gepatcht) auf eine private IP -> Transport lehnt ab.
    client2 = ats_router.make_guarded_client()
    orig = ats_router._resolve_host_ips
    ats_router._resolve_host_ips = lambda h: ["10.0.0.5"]
    refused = False
    try:
        await client2.get("https://example.com")
    except Exception as e:  # noqa: BLE001
        refused = "Egress-Guard" in str(e) or isinstance(e, ats_router.httpx.ConnectError)
    finally:
        ats_router._resolve_host_ips = orig
        await client2.aclose()
    check(refused, "negativ: private Auflösung am Transport abgelehnt (kein Connect)")


if __name__ == "__main__":
    if os.environ.get("JOBRADAR_EGRESS_LIVE") != "1":
        print("test_egress_live: übersprungen (setze JOBRADAR_EGRESS_LIVE=1 zum Ausführen).")
        raise SystemExit(0)
    asyncio.run(run_live())
    print(f"\n==== {PASS} PASS / {FAIL} FAIL ====")
    raise SystemExit(1 if FAIL else 0)
