# GoreeCloud Git

*Your code. Your infrastructure. Your control.*

GoreeCloud Git will be a private, self-hosted home for family software projects. Today it is **an early development draft**: three Python modules that decide whether something may leave a private repository. There is no server, no app and no release yet, and nothing here publishes anything.

## What works

| Module | What it does |
| --- | --- |
| `goreecloud_git.publication` | Keeps every repository private unless its policy, an approval and all checks match one exact export. |
| `goreecloud_git.manifest` | Lists every object, file, person and artifact that one export would send. The same export always gives the same bytes. |
| `goreecloud_git.authorization` | Stores approvals that expire, can be revoked and work once, and remembers exports whose result is unclear. |

See [implemented features](docs/IMPLEMENTED%20FEATURES.md) for the evidence and the limits.

## Try it

You need Python 3.11 or newer and Git 2.45 or newer. There are no other dependencies. Tested on Linux only.

```sh
python3 -m unittest -v
```

List what a branch would send from a local repository:

```python
import subprocess
from goreecloud_git.manifest import Selection, build, candidate
from goreecloud_git.publication import Kind

revision = subprocess.check_output(["git", "rev-parse", "refs/heads/main"], text=True).strip()
item = Selection(
    repository="example", destination="external", kind=Kind.BRANCH, target="main",
    source_ref="refs/heads/main", source_oid=revision, destination_ref="refs/heads/main",
)
manifest = build(".", item)
print(candidate(item, manifest).manifest_sha256)
```

A manifest names people, files and revisions. Keep it private.

## Security and privacy

Report security problems as described in [SECURITY.md](SECURITY.md). The modules read local repositories and write only their own two database files. They send nothing and use no network.

## More

[Roadmap](docs/ROADMAP.md) · [Planned features](docs/PLANNED%20FEATURES.md) · [Integrations](docs/INTEGRATIONS.md) · [Competitive objectives](docs/COMPETITIVE-OBJECTIVES.md) · [Changes](docs/CHANGELOGS.md)

## License

[GPL-3.0-or-later](LICENSE). All code here is original. Git is called as a separate program and is not included.
