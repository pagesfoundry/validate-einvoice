# PagesFoundry e-invoice validation for GitHub Actions

Checks the Factur-X/ZUGFeRD PDFs and CII/UBL XML invoices in your repository on every push and pull
request. Each file goes to `POST /v1/einvoice/validate` (XSD, EN 16931 Schematron and, for a PDF,
PDF/A-3 by veraPDF). Every failed rule shows as an error on the file in the pull request, the job
summary gets a table, and the step fails when any invoice does not pass. Warnings are not errors.

```yaml
name: e-invoices
on: [push, pull_request]
jobs:
  validate:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - uses: pagesfoundry/validate-einvoice@v1
        with:
          api-key: ${{ secrets.PAGESFOUNDRY_API_KEY }}
          paths: |
            invoices/**/*.xml
            invoices/**/*.pdf
```

| Input           | Default                                   | What it does                                        |
| --------------- | ----------------------------------------- | --------------------------------------------------- |
| `api-key`       | (required)                                | A PagesFoundry key; a test key is not billed        |
| `paths`         | `invoices/**/*.xml`, `invoices/**/*.pdf`  | Newline-separated globs; `#` lines are comments     |
| `base-url`      | `https://api.pagesfoundry.com`            | API base URL                                        |
| `fail-on-empty` | `true`                                    | Fail when no file matches (`false`: only a warning) |

Outputs: `checked` and `failed` (file counts).

Files over 10 MB are reported, not sent. 429 and 5xx answers are retried up to three times,
honouring `Retry-After`. The action needs only the runner's Python 3.9+ (no dependencies) and never
prints the key. Each validation counts as one document against your plan.

## Development

`python3 -m unittest discover -s tests` runs the tests against a local fake of the endpoint
(`make integrations-test` runs them with the Zapier and Make tests). The action is published from its
own repository (`action.yml` must be at the root); copy this folder there to release a version. Until
that repository exists (owner item O5), `uses: pagesfoundry/validate-einvoice@v1` is the planned name.
