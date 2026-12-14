---
date: 2026-06-27
type: fix
title: "fix: Egress-Härtung gegen DNS-Rebinding/SSRF-TOCTOU (IP-Pinning-Transport)"
origin: docs/residual-review-findings/feat-ats-extractor-expansion.md
---

# fix: Egress-Härtung gegen DNS-Rebinding/SSRF-TOCTOU (IP-Pinning-Transport)

## Summary

Den serverseitigen Egress so härten, dass DNS-Rebinding den SSRF-Guard nicht mehr umgehen kann: einmal auflösen, jede IP validieren, und die TCP-Verbindung **fest auf eine geprüfte IP** legen — bei erhaltenem Hostname für SNI, Zertifikatsprüfung und `Host`-Header. Umgesetzt als gehärteter, modulweiter `httpx`-Transport, durch den alle ausgehenden ATS-/Discovery-Fetches laufen.

---

## Problem Frame

Der Egress-Guard `is_safe_public_url` (`backend/ats_router.py`) löst den Host per `socket.getaddrinfo` auf und lehnt nicht-öffentliche IPs ab — danach löst `httpx` beim Connect **unabhängig erneut auf**. Ein Angreifer mit kurzer DNS-TTL liefert beim Check eine öffentliche IP und beim Connect eine interne/Metadaten-IP (z. B. `169.254.169.254`): klassisches Check-then-Connect-TOCTOU (DNS-Rebinding). Der Guard validiert einen Hostnamen, nicht den Socket, auf den tatsächlich verbunden wird.

Betroffen ist die gesamte serverseitige Fetch-Fläche, nicht nur der neue Code: `_guarded_get`, `_probe_html`, `fetch_sitemap_hint`, die neun No-Auth-Extraktoren und der Redirect-Hook `_guard_redirect_hook`. Befund: vorbestehender P2 aus dem Tier-2-Code-Review der ATS-Extraktor-Erweiterung (siehe origin: `docs/residual-review-findings/feat-ats-extractor-expansion.md`).

Der entscheidende Mechanismus, der die Lösung sauber macht (httpcore-Quelle `_async/connection.py`): Connect-Ziel und TLS-Hostname laufen auf **getrennten** Pfaden — der TCP-Connect bekommt den Host (austauschbar gegen eine IP auf Backend-Ebene), der TLS-Handshake bekommt `server_hostname` (= Origin-Host, treibt SNI **und** Cert-Hostname-Prüfung). Man kann also auf eine IP verbinden, ohne die Cert-Verifikation zu brechen.

---

## Requirements

- R1. Ausgehende Fetches lösen den Host **genau einmal** auf, validieren **alle** zurückgegebenen IPs als öffentlich routbar und verbinden ausschließlich auf eine dieser geprüften IPs — keine zweite, unabhängige Auflösung beim Connect (schließt das TOCTOU-Fenster „by construction").
- R2. Hostname, SNI, Cert-Hostname-Prüfung und `Host`-Header bleiben der Original-Hostname; TLS-Verifikation bleibt aktiv (`verify=True`). `verify=False` ist KEIN Bestandteil der Lösung.
- R3. Der Schutz gilt **modulweit**: alle ATS-/Discovery-Fetches (Detection-Probe, Sitemap, alle Extraktoren, Detail-Calls, Redirect-Hops) laufen über den gehärteten Transport — nicht nur der neue `_guarded_get`-Pfad.
- R4. Die IP-Validierung deckt die bekannten IPv6-Umgehungen ab — insbesondere IPv4-mapped (`::ffff:a.b.c.d`, CVE-Klasse) inkl. des CPython-`is_loopback`-False-Befunds: gemappte Adresse wird auf das eingebettete IPv4 normalisiert und erneut geprüft.
- R5. Redirects werden weiterhin manuell verfolgt und **pro Hop** re-validiert (`follow_redirects=False`); der gehärtete Transport re-validiert zusätzlich jeden Connect.
- R6. Die Logik (auflösen → validieren → auf geprüfte IP pinnen, private IP ablehnen) ist **offline** testbar über den injizierbaren Resolver; ein **separater, opt-in/gated Live-Smoke-Test** verifiziert echtes HTTPS (TLS/SNI) durch den Transport und die Ablehnung einer auf eine private IP aufgelösten Domain.
- R7. `httpx`/`httpcore` werden gepinnt, da der Transport ein privates Attribut (`_pool._network_backend`) umhüllt; ein Versionswechsel muss bewusst erfolgen.

**Success Criteria**
- Ein Host, der beim Connect auf eine private/Metadaten-IP zeigt, wird abgelehnt — bewiesen durch einen Test, der den Connect-Ziel-Host aufzeichnet und sicherstellt, dass es die geprüfte öffentliche IP ist, nie der Hostname (kein zweites Resolve).
- Ein normaler öffentlicher HTTPS-Host (z. B. `https://example.com`) funktioniert weiterhin durch den Transport (Cert/SNI korrekt) — Live-Smoke-Test grün.
- Die bestehende Offline-ATS-Suite bleibt vollständig grün.

---

## Key Technical Decisions

- **KTD1 — Eigener gehärteter httpx-Transport (Tier 1), kein Forward-Proxy.** Ein `httpx.AsyncHTTPTransport`-Subclass umhüllt sein `_pool._network_backend` mit einem `httpcore.AsyncNetworkBackend`, dessen `connect_tcp` einmal auflöst, validiert und auf eine geprüfte IP verbindet. Vorteil: in-process, keine neue Infra/Ops für den Solo-Host, und httpcore behält den Origin-Host für `server_hostname` → SNI/Cert/Host automatisch korrekt, ohne URL-Umschreibung. Ein Forward-Proxy wäre robuster, aber für einen Solo-Host unverhältnismäßiger Betriebsaufwand. Referenz-Implementierung: PrefectHQ/prefect `src/prefect/utilities/urls.py` (PR #21591, „Fix DNS rebinding TOCTOU bypass").
- **KTD2 — Modulweite Anbindung über eine gemeinsame Client-Factory.** Alle ATS-/Discovery-Clients werden über eine zentrale Factory erzeugt, die den gehärteten Transport (plus `verify=True`, `follow_redirects=False`, Redirect-Guard-Hook) setzt. Damit erben alle Fetches den Schutz an einer Stelle, statt ihn pro Call-Site zu wiederholen.
- **KTD3 — Validierungs-Kern wird wiederverwendet und IPv6-gehärtet.** Die IP-Klassifikation aus `_ip_is_public` bleibt der Kern; sie wird um IPv4-mapped-Normalisierung erweitert (`::ffff:a.b.c.d` → eingebettetes IPv4 erneut prüfen), da CPython `("::ffff:127.0.0.1").is_loopback` fälschlich `False` liefert.
- **KTD4 — Kein URL-Rewriting, keine `sni_hostname`-Extension.** Der Tier-1-Backend-Ansatz lässt den Origin-Host unangetastet; `handle_async_request` wird NICHT überschrieben (das würde `self._origin.host` mutieren und SNI/TLS brechen). Die `sni_hostname`-Request-Extension (Tier 2) ist nur die dokumentierte Fallback-Variante und hier nicht nötig.
- **KTD5 — `is_safe_public_url` bleibt als billige Vorprüfung.** Schema-Check (nur http/https) und frühe Ablehnung offensichtlich interner Ziele bleiben vor dem Connect erhalten; der Transport ist die verbindliche Durchsetzung. Doppelte Auflösung wird vermieden, indem der Transport die maßgebliche Stelle ist (die Vorprüfung darf zusätzlich auflösen, ist aber nicht sicherheitstragend).
- **KTD6 — Versionspinning.** `httpx` und `httpcore` werden in `backend/requirements.txt` auf kompatible Bereiche gepinnt (aktuell httpx 0.28.x / httpcore 1.0.x), weil der Transport ein privates httpcore-Attribut umhüllt.

---

## High-Level Technical Design

Getrennte Pfade in httpcore (verifiziert): Connect-Host ist austauschbar, `server_hostname` bleibt der Origin-Host und treibt SNI + Cert-Prüfung. Der gehärtete Backend ersetzt nur den Connect-Schritt.

```mermaid
flowchart TB
  A[make_guarded_client: verify=True, follow_redirects=False, Redirect-Hook] --> B[GuardedTransport]
  B --> C[GuardedBackend.connect_tcp host port]
  C --> D[einmal: getaddrinfo host -> IPs]
  D --> E{alle IPs öffentlich? IPv6/IPv4-mapped-geprüft}
  E -->|nein| X[Verbindung ablehnen -> Fehler]
  E -->|ja| F[wrapped.connect_tcp auf geprüfte IP]
  F --> G[TLS: server_hostname = Origin-Host -> SNI + Cert-Prüfung]
  G --> H[Request läuft; Pool-Key bleibt Origin host/port]
  subgraph Redirects
    I[_guarded_get folgt Hops manuell] --> J[pro Hop is_safe_public_url + erneuter gehärteter Connect]
  end
```

---

## Implementation Units

### U1. IPv6-/IPv4-mapped-Härtung des IP-Klassifikators

- **Goal:** `_ip_is_public` so härten, dass IPv4-mapped- und exotische IPv6-Formen nicht durchrutschen — Grundlage für den Transport.
- **Requirements:** R4
- **Dependencies:** keine
- **Files:** `backend/ats_router.py` (`_ip_is_public`); `backend/test_discovery_ats.py`
- **Approach:** Vor der bestehenden Klassifikation: ist die Adresse IPv4-mapped (`ip.ipv4_mapped` gesetzt), auf das eingebettete IPv4 normalisieren und dieses prüfen. Beibehalten: Ablehnung bei `is_loopback`/`is_private`/`is_link_local`/`is_reserved`/`is_multicast`/`is_unspecified`; ansonsten `is_global`. Defensiv gegen den CPython-Befund, dass `("::ffff:127.0.0.1").is_loopback` `False` ist.
- **Patterns to follow:** bestehende `_ip_is_public`-Struktur.
- **Test scenarios:**
  - `::ffff:127.0.0.1` → nicht öffentlich (über ipv4_mapped-Normalisierung).
  - `::ffff:10.0.0.5` / `::ffff:169.254.169.254` → nicht öffentlich.
  - `::1`, `fe80::1`, `fc00::1` → nicht öffentlich.
  - reguläre öffentliche v4 (`93.184.216.34`) und v6 (`2606:2800:220:1::*`) → öffentlich.
- **Verification:** alle gemappten/internen Formen abgelehnt, öffentliche akzeptiert; Offline-Suite grün.

### U2. Gehärteter Resolve-Validate-Pin-Transport

- **Goal:** Einen `httpx`-Transport bauen, der einmal auflöst, alle IPs validiert und nur auf eine geprüfte IP verbindet.
- **Requirements:** R1, R2, R7
- **Dependencies:** U1
- **Files:** `backend/ats_router.py` (neuer `GuardedTransport` + `GuardedBackend`, Konstanten); `backend/test_discovery_ats.py`
- **Approach:** `httpx.AsyncHTTPTransport`-Subclass, der `self._pool._network_backend` mit einem `httpcore.AsyncNetworkBackend`-Wrapper ersetzt. Der Wrapper überschreibt nur `connect_tcp(host, port, timeout, local_address, socket_options)`: Host über den injizierbaren Resolver (`_resolve_host_ips`, bereits vorhanden und in Tests gemockt) einmal auflösen, jede IP mit dem gehärteten `_ip_is_public` prüfen, bei Erfolg `wrapped.connect_tcp` auf die erste geprüfte IP (Fallback über weitere geprüfte IPs), sonst Verbindung ablehnen. `connect_unix_socket`/`sleep` an den Wrapped-Backend weiterreichen. Blockierende Auflösung off-loop ausführen. `handle_async_request` NICHT überschreiben (KTD4).
- **Technical design (direktional, keine Implementierungsvorgabe):**
  - `connect_tcp`: `ips = resolve(host)`; wenn leer oder eine IP nicht öffentlich → `raise` (Connect-Fehler/Guard-Fehler); sonst Verbindung auf eine geprüfte IP, Origin-Host unverändert (httpcore setzt `server_hostname` daraus).
  - Resolver-Indirektion über das vorhandene `_resolve_host_ips`, damit Tests denselben Mock nutzen.
- **Patterns to follow:** Prefect `SSRFProtectedAsyncHTTPTransport` (Backend-Wrapper-Form); bestehender `_resolve_host_ips`/`_ip_is_public`.
- **Test scenarios:**
  - Recording-Backend: `connect_tcp` zeichnet den Connect-Ziel-Host auf → bei öffentlichem Resolve ist das Ziel die geprüfte **IP**, nicht der Hostname (beweist Single-Resolve/Pinning).
  - Resolver liefert `["10.0.0.5"]` → Connect wird abgelehnt (Fehler), kein Connect auf den Wrapped-Backend.
  - Resolver liefert `["93.184.216.34", "10.0.0.1"]` → abgelehnt (eine private Geschwister-IP verwirft die ganze Auflösung).
  - Resolver leer/Fehler → abgelehnt (fail-closed).
- **Verification:** Pinning bewiesen, private/gemischte/leere Auflösung abgelehnt; Offline-Suite grün.

### U3. Modulweite Client-Factory + Anbindung aller Egress-Pfade

- **Goal:** Eine gemeinsame Factory liefert den gehärteten Client; alle ATS-/Discovery-Fetches laufen darüber.
- **Requirements:** R3, R5
- **Dependencies:** U2
- **Files:** `backend/ats_router.py` (`make_guarded_client`/Factory; `extract_jobs`-Client-Konstruktion; Sicherstellen, dass `_probe_html`, `fetch_sitemap_hint`, `run_extractor`/Extraktoren und Detail-Calls den Factory-Client nutzen); ggf. `backend/scheduler.py`/`backend/career_crawler.py`, falls dort eigene ATS-Clients erzeugt werden; `backend/test_discovery_ats.py`
- **Approach:** Factory setzt `transport=GuardedTransport(...)`, `verify=True`, `follow_redirects=False`, Redirect-Guard-Hook. `extract_jobs` nutzt im `owns_client`-Zweig die Factory. Aufrufer, die einen Client übergeben, erhalten in der Doku/Signatur den Hinweis, einen Factory-Client zu übergeben; wo `extract_jobs` ohne Client gerufen wird (Default-Pfad), ist der Schutz automatisch. Den generischen `career_crawler`-Fallback (bewusst `verify=False` für KMU-Seiten mit kaputten Certs) gesondert behandeln: dort greift der Egress-Guard weiterhin per Vorprüfung; ob der gehärtete Transport auch dort sinnvoll ist, wird in Open Questions geklärt.
- **Patterns to follow:** bestehende Client-Konstruktion in `extract_jobs` (`event_hooks`, `verify`, `timeout`).
- **Test scenarios:**
  - `extract_jobs` (Default, ohne übergebenen Client) nutzt einen Client mit `GuardedTransport` (Konstruktions-Assertion bzw. Verhaltens-Assertion über den Recording-Backend).
  - Ein Extraktor-Fetch auf einen Host, der (per gemocktem Resolver) auf eine private IP zeigt, liefert `[]` und stellt keinen Connect her.
  - Regression: alle bestehenden Extraktor-Tests bleiben grün (Factory bricht nichts).
- **Verification:** alle Egress-Pfade laufen über den gehärteten Transport; Default-Pfad ist automatisch geschützt; Offline-Suite grün.

### U4. Live-Smoke-Test (opt-in/gated) + Versionspinning

- **Goal:** Real-Netz/TLS durch den Transport verifizieren und die Versionsabhängigkeit absichern.
- **Requirements:** R6, R7
- **Dependencies:** U2, U3
- **Files:** `backend/test_e2e_live.py` (oder ein neuer gated Test); `backend/requirements.txt` (Pinning-Kommentar/Bereich)
- **Approach:** Ein opt-in-Test (z. B. über Umgebungsvariable/Marker gated, analog zum bestehenden `test_e2e_live.py`), der (a) `GET https://example.com` durch den gehärteten Client ausführt und 200/TLS-Erfolg prüft (beweist: SNI/Cert nicht gebrochen) und (b) eine Domain, die per gemocktem/aufgelöstem privaten Ziel auf eine interne IP zeigt, als abgelehnt nachweist. `requirements.txt`: `httpx`/`httpcore` mit oberer Schranke versehen oder Pinning-Kommentar (privates Attribut umhüllt).
- **Patterns to follow:** `backend/test_e2e_live.py` (bestehende Live-Test-Gating-Konvention).
- **Test scenarios:**
  - Live: öffentlicher HTTPS-Host → 200, TLS verifiziert (gated; übersprungen, wenn Netz/Opt-in fehlt).
  - Live/halb-live: `127.0.0.1.nip.io`-artiger Name (öffentlicher DNS-Name → private IP) → Ablehnung vor dem TLS-Handshake.
- **Verification:** Live-Smoke grün, wenn aktiviert; sauber übersprungen, wenn nicht; Versionsschranke gesetzt.

---

## Scope Boundaries

**Deferred to Follow-Up Work**
- Migration des generischen `career_crawler`-Pfads (`verify=False`) auf den gehärteten Transport, falls die Untersuchung in U3 zeigt, dass es ohne TLS-Verifikation sinnvoll ist (eigener Schritt — andere Trust-Annahmen für KMU-Seiten mit kaputten Certs).
- Auslagern der Egress-Härtung in ein gemeinsames Util-Modul, falls weitere Subsysteme ausgehende Fetches bekommen.

**Out of scope**
- Forward-Proxy-Egress-Architektur (bewusst zugunsten des In-Process-Transports verworfen, KTD1).
- Die bereits erledigten P3-Härtungen (Streaming-Download-Cap, Detail-Timeout).
- Nicht-Egress-Sicherheitsthemen.

---

## Open Questions (Deferred to Implementation)

- Greift `career_crawler.crawl_site` (bewusst `verify=False`) heute überhaupt durch `is_safe_public_url`, und soll der gehärtete Transport dort (ohne TLS-Verifikation) ebenfalls verwendet werden? Live-Befund gegen den Code entscheidet (sonst Folge-Plan).
- Exakte obere Versionsschranke für `httpx`/`httpcore` (privates `_pool._network_backend`-Attribut) — gegen die installierten Versionen (httpx 0.28.1 / httpcore 1.0.9) festlegen.
- Ob die billige `is_safe_public_url`-Vorprüfung beibehalten wird (frühe Ablehnung + Schema-Check) oder doppelte Auflösung vermieden werden soll — Standard: Vorprüfung als nicht-sicherheitstragende Schicht behalten.

---

## Risks & Dependencies

- **Privates httpcore-Attribut.** Der Transport umhüllt `_pool._network_backend`; ein httpx/httpcore-Upgrade kann das brechen. Mitigation: Versionspinning (KTD6) + der gated Live-Smoke-Test fängt einen Bruch früh.
- **Offline-Untestbarkeit der echten TLS-Schicht.** Die Offline-Suite mockt `httpx.AsyncClient` vollständig; sie testet die Resolve-Validate-Pin-**Logik** (über den gemockten Resolver + Recording-Backend), nicht den echten TLS-Connect. Der Live-Smoke-Test (U4) schließt die Lücke — vor dem Merge ausführen.
- **Connection-Pool-Reuse.** httpcore keyt den Pool nur über `Origin(scheme, host, port)`, nicht über die IP. Der Tier-1-Ansatz ist sicher, weil die Connect-IP frisch aus der validierten Menge stammt und der Origin-Host pro echtem Hostname unverändert bleibt; kein Pinning per Host-Mutation.
- **Redirect-Hops.** `follow_redirects=False` + manuelle Re-Validierung pro Hop (bereits in `_guarded_get`); der gehärtete Connect re-validiert zusätzlich jeden Hop.

---

## Sources & Research

- **Externe Recherche (2026-06-27):** httpcore-Quelle `_async/connection.py` (Connect-Host vs. `server_hostname` getrennt; `server_hostname` treibt SNI + Cert-Prüfung); kein pluggable Resolver in httpx/httpcore (encode/httpx #2811) → Custom-Network-Backend ist der vorgesehene Weg; Referenz-Implementierung PrefectHQ/prefect `src/prefect/utilities/urls.py` (PR #21591) + Tests; `sni_hostname`-Extension (httpcore ≥ 0.17.2) als Tier-2-Fallback; IPv4-mapped/IPv6-Fallstricke (CVE-2026-26324-Klasse, CPython #117566); Test-Hinweise (kein respx — patcht oberhalb der DNS-/IP-Schicht; `getaddrinfo` mocken; `nip.io`/`sslip.io` für Live-Rebinding); OWASP SSRF Prevention Cheat Sheet. Off-the-shelf-Alternative `httpx-secure` (offiziell gelistet) bewusst zugunsten der am Validierungskern verankerten In-Process-Lösung verworfen.
- **Code-Anker:** `backend/ats_router.py` (`is_safe_public_url`, `_ip_is_public`, `_resolve_host_ips`, `_guarded_get`, `_guard_redirect_hook`, `_probe_html`, `fetch_sitemap_hint`, `extract_jobs`-Client-Konstruktion); `backend/test_discovery_ats.py` (gemockter `_resolve_host_ips`, `FakeAsyncClient`); `backend/test_e2e_live.py` (Live-Test-Gating); `backend/requirements.txt` (httpx/httpcore).
- **Origin:** `docs/residual-review-findings/feat-ats-extractor-expansion.md` (P2-Residual, modulweit).
