# Planned features

None of this exists yet.

| Priority | Feature | Done when |
| --- | --- | --- |
| 1 | Publishing step that uses the manifest and the approvals, tested against a throwaway destination | It never forces a push, checks the destination before and after, and stops when something is unclear |
| 1 | Real scanners behind the nine checks | Each result names the scanner, its version and the exact manifest |
| 2 | Choice of a Git server engine. Forgejo is preferred | License, source, dependencies and a repeatable build are checked |
| 2 | Private hosting with sign-in and recovery | Clone, push, refusal and restore are tested with invented repositories |
| 3 | Reviews, isolated build runners, packages and signed releases | Each has tests for what must be refused |
| 3 | Desktop, mobile, web and command line clients | They meet the same permission checks as the server |
| Later | Git LFS and submodules in exports | Their content is listed and checked like everything else |
