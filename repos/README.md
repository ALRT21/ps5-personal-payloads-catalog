# Tracked repositories

Each `.txt` file in this folder lists GitHub repositories to track, one per line
(`https://github.com/owner/repo` or `owner/repo`). Lines starting with `#` are ignored.

The management page creates one file per repository, named `owner__repo.txt`.

`order.json` holds the custom order of the payloads and the date each repository was added.
The management page keeps it up to date; repositories missing from it go last.
