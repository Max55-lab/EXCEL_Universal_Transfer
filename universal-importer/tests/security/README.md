# Sigurnosne provjere (vanjski alati)

Ovi alati se **ne kopiraju u projekt** i ne pokreću se automatski u pytestu. Dodani su kao konfiguracija za opcionalne provjere prije izdanja.

## OWASP ZAP (Apache-2.0)

```bash
# lokalno, samo za test: UI_AUTH_ENABLED=0 python app.py
python zap-baseline.py -t http://127.0.0.1:5000 -c tests/security/zap-baseline.conf
```

Konfiguracija očekuje zaglavlja koja aplikacija sada postavlja u `app.py`:
`X-Content-Type-Options`, `X-Frame-Options`, `Content-Security-Policy`, `Permissions-Policy`, `Referrer-Policy`.

## Trivy (Apache-2.0)

```bash
trivy image universal-importer:latest
trivy fs --scanners vuln,secret .
```

## Snyk (komercijalni plan za neke značajke)

```bash
snyk test --file=requirements.txt --package-manager=pip
```

Napomena: OWASP Juice Shop je namjerno ranjiva demo aplikacija (MIT). Koristan je za učenje, ali ga ne treba pokretati uz produkcijski Universal Importer.
