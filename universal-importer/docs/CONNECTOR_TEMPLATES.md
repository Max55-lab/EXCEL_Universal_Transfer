# Clean-room connector templates

Ove templateje koriste **postojeći generički HTTP okvir** (`services/integration_connectors.py`, `rest` tip i `target_config` polja). Nisu kopija koda iz `databridge-d365` (AGPL) niti iz Airbyte/n8n; napisani su na temelju javnih REST konvencija i našeg JSON ugovora.

## Dynamics 365 / Dataverse (clean-room)

Ciljni URL (target):
```
https://<org>.api.crm.dynamics.com/api/data/v9.2/accounts
```

`target_config` (API driver):
```json
{
  "duplicate_strategy": "update",
  "lookup_url": "https://<org>.api.crm.dynamics.com/api/data/v9.2/accounts",
  "lookup_method": "GET",
  "lookup_field": "emailaddress1",
  "lookup_source_field": "email",
  "update_url_template": "https://<org>.api.crm.dynamics.com/api/data/v9.2/accounts({id})",
  "update_method": "PATCH",
  "response_id_path": "accountid",
  "headers": {
    "OData-MaxVersion": "4.0",
    "OData-Version": "4.0",
    "Prefer": "return=representation"
  }
}
```

Bilješke:
- Token se never šalje iz UI-ja; sprema se server-side u `encrypted_api_key`.
- `assert_safe_url_resolved` + no-redirect vrijede i za lookup i za update.
- Ako lookup vrati više zapisa za isti ključ, red se označava greškom (fail-closed).
- Za stvaranje novog zapisa koristi `duplicate_strategy: "create"` (POST na target URL).

## Generički REST obrazac

| Polje | Svrha |
|---|---|
| `duplicate_strategy` | `create` / `update` / `skip` |
| `lookup_url`, `lookup_method`, `lookup_field`, `lookup_source_field` | provjera postoji li zapis |
| `update_url_template`, `update_method` | `{id}` se zamjenjuje ID-om iz lookupa |
| `response_id_path` | put do ID-a u odgovoru (npr. `data.id`, `accountid`) |
| `allow_private_url` | samo za lokalno testiranje, nikad u produkciji |

Isti obrazac vrijedi za Airtable, Notion, Salesforce i druge REST ciljeve koji su već u `services/integration_connectors.py`; razlika je samo u URL-u i dodatnim headerima.
