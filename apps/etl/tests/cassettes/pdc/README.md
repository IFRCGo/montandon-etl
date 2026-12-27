# PDC cassettes

VCR.py cassettes for the PDC end-to-end tests in `apps/etl/tests/sources/pdc_e2e_test.py`. The tests run with `record_mode="none"`, so they never reach the network: a request that isn't in the cassette fails the test. Requests match on method, URI and body, so each search page and window has its own response.

## Where they come from

`scripts/build_pdc_cassettes.py` builds them from `apps/etl/tests/dataset/pdc/` and from crafted cases (429, 5xx, paging, repeated snapshots). Run it after you change it:

```sh
PYTHONPATH=. python scripts/build_pdc_cassettes.py
```

The cassette of a test has the test's name. Tests that share a cassette name it with `@pytest.mark.default_cassette`. The paging tests load extra cassettes from their `@pytest.mark.vcr(...)` arguments, because pre-commit allows files up to 100 KB.

## Real recordings

`real/` has cassettes recorded from real PDC for `apps/etl/tests/sources/pdc_real_e2e_test.py`: two short EARTHQUAKE windows (one search page each) with their polygons, exposure lists and snapshots. They are split into parts under 100 KB, in the order of the requests. A real search page of 100 hazards is 110 to 190 KB, so a chunk that pages can't be kept here.

## Re-record against real PDC

You need `PDC_SENTRY_AUTHORIZATION_KEY` in the environment. The tests set the base URL to `https://sentry.pdc.org` and search the `VOLCANO` type only.

1. Delete the cassette, or use `--record-mode=rewrite` instead of `once`.
2. Record one test at a time:

   ```sh
   pytest apps/etl/tests/sources/pdc_e2e_test.py -k test_historical_load_rows_are_held_until_pushed --record-mode=once
   ```

3. Check the diff of the cassette before you commit it.

Credentials are filtered before a cassette is saved: the `Authorization` header, and the ArcGIS `token` query parameter and `username` / `password` form fields.

Things to know:

- Real data has other hazards and snapshots. Pick a window in the test that gives the shape the test needs (for example 237 hazards for the three-page test), and update the counts in the asserts.
- A recording saves every request to the test's own cassette, not to the extra ones.
- The failure cases (429, 5xx, timeouts, a failed snapshot) can't be recorded. Keep them from the script.
- The tests patch out the 5 second pause between historical requests that PDC asked for. Recording many tests at once sends requests to PDC without the pause.
