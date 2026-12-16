# Data dictionary: accounts

The weekly numbers source has one row per reporting week with two columns.

| Column            | Meaning                                                     |
| ----------------- | ----------------------------------------------------------- |
| `accounts`        | Every account that exists at the end of the reporting week. |
| `active_accounts` | The accounts that signed in at least once during that week. |

The column `active_users` is retired and `active_accounts` replaces it.
