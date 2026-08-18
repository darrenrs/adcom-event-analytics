# Known Player-Count Discrepancies

Last checked against the API: 2026-08-17

This table records LTEs for which the population currently returned by the API
does not equal the number of player rows preserved in the selected CSV
artifact. The two values are observations made at different times. The API
value must not overwrite the historical rows stored on disk.

| LTE GUID | Event name | Event date range (UTC) | Players currently returned by API | Player rows observed on disk |
|---|---|---|---:|---:|
| `058b117f-92d0-45de-8882-06ba8a00c329` | stone | 2022-08-25 16:00 – 2022-08-29 20:00 | 0 | 54,582 |
| `1becae93-9877-4e6e-8a77-9ac3b9228dbb` | space | 2022-09-29 16:00 – 2022-10-03 20:00 | 109,137 | 109,135 |
| `c6303f35-0e5d-4c56-9ec4-c5b7f2a7edd5` | defense | 2022-10-11 16:00 – 2022-10-13 00:00 | 84,152 | 84,143 |
| `1863bd61-ca88-484c-bdec-c09088d53a8f` | spooky | 2022-10-20 16:00 – 2022-10-31 20:00 | 149,555 | 149,552 |
| `80a92c8a-8fc2-4839-8feb-c53e94fd3916` | ninja | 2023-10-19 16:00 – 2023-10-23 20:00 | 102,116 | 102,010 |
| `721038b6-9233-430c-844e-1735420f91cc` | fuspet | 2024-01-27 23:00 – 2024-01-30 03:00 | 82,024 | 82,026 |
| `a4b09253-e45a-4f5d-b334-07e5942c1b1b` | fuspet | 2024-05-06 23:00 – 2024-05-09 03:00 | 77,556 | 77,557 |

For the old-schema `defense` and `spooky` CSVs, stored row count is not the
same as the canonical inferred `playerCount`. Their source positions contain
10 and 4 gaps respectively, producing inferred counts of 84,153 and 149,556.
Those known source omissions are separate from the later API discrepancies.

## Total Accuracy
(Date range 2022-08-25 to 2024-12-30)

Total assumed population: 19,332,139
Missing records: 348
Excess records: 3
Net: 345 missing
Population represented in the database: 99.9982%
Stored rows not known to be excess: 99.99998%