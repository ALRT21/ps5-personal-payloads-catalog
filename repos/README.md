# Tracked repositories

Each `.txt` file in this folder lists GitHub repositories to track, one per line
(`https://github.com/owner/repo` or `owner/repo`). Lines starting with `#` are ignored.

The management page creates one file per repository, named `owner__repo.txt`.

To publish several files of a release, list them after `#`, separated by commas; `*` stands for any
text, such as the version: `https://github.com/owner/repo#tool_*.elf,helper.elf`. Without that, only
the release's first `.elf`/`.bin` is published. Files inside a `.zip` are written as `zip/file`
(`#fan-target*.zip/fan_target_70c.elf`); `#fan-target*.zip/` alone only lists the `.zip`'s contents.

`order.json` holds the custom order of the payloads and the date each repository was added.
The management page keeps it up to date; repositories missing from it go last.
