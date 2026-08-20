### Tally Connector

Configurable ERPNext ↔ TallyPrime connector (company product).

### Documentation

- **[Connection PoC Guide](docs/CONNECTION_POC_GUIDE.md)** — step-by-step Tally gateway test (curl, scripts, first voucher sync)
- **[Development Plan](docs/DEVELOPMENT_PLAN.md)** — what is proven, what to build next, milestones A–F
- PoC assets: `docs/poc_assets/` (XML samples, PowerShell, bash, Python)

### Installation

You can install this app using the [bench](https://github.com/frappe/bench) CLI:

```bash
cd $PATH_TO_YOUR_BENCH
bench get-app $URL_OF_THIS_REPO --branch version-16
bench install-app tally_connector
```

### Contributing

This app uses `pre-commit` for code formatting and linting. Please [install pre-commit](https://pre-commit.com/#installation) and enable it for this repository:

```bash
cd apps/tally_connector
pre-commit install
```

Pre-commit is configured to use the following tools for checking and formatting your code:

- ruff
- eslint
- prettier
- pyupgrade

### License

mit
