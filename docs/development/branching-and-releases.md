# Branching, versioning, and releases

- **Status:** Proposed
- **Scope:** Aixand Suite and its independently versioned components where applicable
- **Versioning:** Semantic Versioning 2.0.0

## Branch names

| Branch | Purpose |
| --- | --- |
| `main` | Integration branch for the current roadmap milestone. |
| `feat/<slug>` | Feature implementation. |
| `fix/<slug>` | Ordinary bug fix. |
| `refactor/<slug>` | Internal redesign. |
| `docs/<slug>` | Documentation change. |
| `test/<slug>` | Test improvements. |
| `release/<major>.<minor>` | Optional stabilization and maintenance branch for one minor line, such as `release/0.2`. |
| `hotfix/<slug>` | Urgent correction based on the affected release branch. |

Use lowercase, hyphen-separated names. Keep topic branches short-lived and
delete them after integration. Use tags and release metadata for alpha, beta,
and RC labels. Keep a release branch only while its release line needs support.

## Milestone workflow

1. Integrate the current milestone on `main` using short-lived topic branches.
2. Once the beta gate passes, create an annotated tag such as `v0.2.0-beta.1`
   from the validated commit and publish the beta with its release notes.
3. Advance `main` to the next milestone once the beta is published. For example,
   publish the v0.2.0 provider beta before moving `main` to v0.3.0 Connect work.
4. Create `release/0.2` from the validated commit or its beta tag if the v0.2 line
   needs independent fixes, another beta, or finalization. The branch can be
   created when cutting the beta or later. Tag subsequent releases for that line
   from the release branch.
5. Decide explicitly whether to continue support, issue a final release, or
   retire each older line. Retain its tags and release notes after retirement.

## Versioning and tags

Use `MAJOR.MINOR.PATCH[-PRERELEASE]`. Suite Git tags add a `v` prefix. The minor
version identifies a roadmap milestone. Patch versions maintain a finalized line.

| Tag | Meaning |
| --- | --- |
| `v0.2.0-alpha.1` | Optional early test build for the v0.2.0 milestone. |
| `v0.2.0-beta.1` | First beta build that passes the declared scope's beta gate. |
| `v0.2.0-beta.2` | Another validated beta build of the same milestone. |
| `v0.2.0-rc.1` | Optional release candidate with frozen scope. |
| `v0.2.0` | Optional final release of the v0.2.0 milestone. |
| `v0.2.1` | Maintenance patch for a finalized v0.2.x release. |
| `v1.0.0` | First stable public contract with documented compatibility guarantees. |

Create annotated tags from validated, reproducible commits. Keep published tags
and artifacts immutable. For a defective release, publish a new tag and mark the
old release superseded or withdrawn. Mark alpha, beta, and RC builds as
prereleases on GitHub. An older line can publish a final release after a newer
line publishes a beta.

Each component owns its version and tag history. Record the tested component
versions in the Suite composition or lockfile. Use the component's own tag
conventions for its releases. [Component and product releases](releases.md)

## Release quality gates

- **Alpha.** An optional build for early testing or architecture evaluation.
  It must install or run for its stated purpose. Document incomplete features,
  unsupported paths, and known risks.
- **Beta.** Implement the declared scope and demonstrate the primary workflows
  in representative use. Check timeouts, unavailable providers, invalid
  configuration, cancellation, partial failures, and recovery where
  applicable. Resolve release-blocking defects, including silent data loss and
  indefinitely stuck execution. Essential regression, CI, build, packaging, and
  install checks must pass. Document limitations, install instructions, breaking
  changes, and any minor defects.
- **RC.** Optional. Freeze final scope and accept release-blocking fixes.
  Verify clean installs, applicable upgrades or migrations, regressions, and
  compatibility.
- **Final v0.x.0.** Optional. Confirm sustained real-world reliability and resolve
  known blockers. Document supported behavior and maintenance status.
- **v1.0.0.** Publish the supported APIs, schemas, configuration, extension
  contracts, and compatibility guarantees. Validate migration paths, platform
  support, security, and core workflows.

Include scope, changes, fixes, limitations, breaking changes, upgrade notes,
supported platforms and providers, tested component versions, and artifact
checksums where applicable. [Native qualification and GitHub releases](releases/composition.md#native-qualification-and-github-releases)

## Fixes and support

Identify affected supported lines and prefer fixing the oldest affected line when
practical. Forward-port discrete fixes to newer affected lines and `main` with
`git cherry-pick -x <commit>`. Adapt the fix where code has diverged. Validate each
target separately and record whether it was fixed, unaffected, deferred, or
unsupported. Keep version bumps and release notes separate from portable fixes
when possible.

The latest published beta is the primary supported testing release. Maintain at
most one older line by default. Announce retirements in the release notes and
give security and data integrity issues priority. Use focused pull requests and
passing relevant CI. Protect `main` and active `release/*` branches against
force pushes and deletion through repository settings.
