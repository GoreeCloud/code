# Implemented features

Development draft. Checked on Linux with Python 3.13.5 and Git 2.47.3, for repositories with SHA-1 and with SHA-256 object IDs. Other systems are untested.

## Policy (`publication`)

- Four classes: private (the default), restricted, public release and public mirror. Each allows only certain kinds of export.
- An export is eligible only if the current policy, the approval and all nine checks belong to exactly that export.

## Manifest (`manifest`)

- Six kinds of export: branch, tag, release, snapshot without history, component with selected paths, and artifacts.
- Lists each Git object with its ID, type, size and SHA-256, each file with its mode, every author, committer and tagger, and each artifact with its SHA-256.
- Recalculates every object ID from the content, so a damaged or exchanged object is refused.
- Refuses an export when the source moved, when the destination has history that the source lacks, or when a published tag would move.
- Checks the complete exported history, not only the newest files. Refuses submodules, Git LFS files, links that point outside, unusual modes, hidden characters in names, and names that differ only in upper and lower case.
- Refuses shallow and partial copies. Ignores replaced objects and Git settings from the environment.
- Has limits for the number and size of objects.

## Approvals (`authorization`)

- An approval belongs to one exact export, lasts at most seven days and works once.
- A revocation saved before the export is reserved stops it. A later one reports that it came too late.
- Every policy change ends all older approvals of that repository.
- Only the newest result of each check counts, for at most 24 hours.
- An export with an unclear result blocks its target until somebody has checked the destination. Nothing is sent again by itself.
- Two processes that use the same approval at the same time cannot both get it.
- Stops when the clock goes back.

## Limits

- Nothing signs people in, scans content, or publishes. The calling program must provide trusted identities and scan results.
- Names inside commit messages, such as co-authors, are not in the list of people.
- A program that can write to the database files can change approvals. Use separate accounts for scanners and approvals.
- These modules have not been reviewed by anyone outside the project.
