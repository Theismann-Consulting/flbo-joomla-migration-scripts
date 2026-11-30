# Testing

* `pipenv run pytest -q`: offline tests of the core logic (upgrade paths, SQL splitting and schema resume, update-log
  parsing, template rules and their idempotency, contact-tab generation for Joomla 4 and 6, visual verdicts, the example
  migration settings). Fixtures in `tests/fixtures/` come from real servers.
* `tests/docker/setup.sh [--forwarding]`: a throwaway Joomla 3.10.12 (MariaDB + SFTP + PHP 8.0) seeded with
  typical problems. It writes `sites/local-j3test.env` (DB via the HTTP bridge, like IONOS). `tests/docker/simulate.sh
  upgrade 4.4.14 | dbfix` fakes the admin clicks for pipeline tests. Remove it with
  `docker compose -f tests/docker/docker-compose.yml down -v`.
