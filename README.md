# react-app-workflows

Shared workflows that build, test, visually check, and deploy React apps to the
preview environment. Each app repository decides which events call the
[shared workflow](.github/workflows/workflow.yml).

## Workflow overview

```text
App push, tag, or pull request
           |
       +---+--------------------+
       |                        |
  Build and test           Visual checks
       |                   (PRs only;
  Build successful?         independent)
     /       \
   No         Yes
   |           |
  Stop    Deploy preview
               |
         Clear site cache
```

- **Build and test:** install dependencies, lint, run the app's tests, build the
  app, and save the build and test results.
- **Visual checks:** run independently of build and deployment on pull requests.
  If the app has a Backstop configuration, start a local preview, run available
  safety checks, and compare screenshots with committed reference images. Apps
  without a configuration skip visual testing successfully.
- **Deploy:** for eligible NCIOCPL repositories, deploy the saved build as soon
  as the build succeeds, without waiting for Backstop. Clear the site cache
  afterward. Push/tag runs intentionally skip visual checks. A failed, skipped,
  or cancelled build, or a cancelled workflow run, blocks deployment.

## Where the flow can fail

| Stage          | Examples                                                                                                                            | Outcome                                                                                     |
| -------------- | ----------------------------------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------- |
| Setup          | Checkout, authentication, dependency, or browser installation fails                                                                 | Build setup failure blocks deployment; Backstop setup failure does not.                    |
| Build and test | Linting, app tests, or the build fails                                                                                              | Deployment is blocked.                                                                      |
| Visual checks  | Invalid configuration, preview startup failure, failed safety checks, capture errors, missing references, or screenshot differences | Backstop remains failed for visibility; deployment is allowed if the build succeeded.       |
| Save results   | Build or visual-evidence artifact upload fails                                                                                      | Build artifact failure blocks deployment; visual-evidence upload failure does not.          |
| Deployment     | Upload or cache clearing fails                                                                                                      | Deployment is marked failed; the site may already be updated or still serve cached content. |

Build and visual jobs run independently. Deployment depends only on the build,
so it can overlap Backstop if visual checks are still running. Backstop's result,
including cancellation of just that job, does not gate deployment. A failed
Backstop job still marks the visual check and workflow as failed; it does not
roll back an already deployed preview.

## Reviewing visual failures

When available, download the visual job's artifacts to inspect screenshots,
differences, logs, and capture-environment information. Early setup failures may
leave only partial evidence.

- **Unexpected change or capture error:** fix the underlying issue and rerun.
- **Intentional visual change:** review the affected images, manually update the
  app's reference images, commit them, and rerun the workflow.

## Generating reference images

Reference generation is separate from PR comparisons, following NCIDS's manual
generation pattern. The reusable
[generate-bs-images.yml](.github/workflows/generate-bs-images.yml) workflow runs
`backstop reference`; the normal workflow continues to run `backstop test`.

Add a manual entry point in the **app repository** at
`.github/workflows/generate-bs-images.yml`:

```yaml
name: Generate Backstop Reference Images
on: workflow_dispatch
jobs:
  generate_images:
    permissions:
      contents: read
      packages: read
    uses: nciocpl/react-app-workflows/.github/workflows/generate-bs-images.yml@<workflow-ref>
    # For apps in a subdirectory, uncomment and set app_path:
    # with:
    #   app_path: apps/search
    secrets: inherit
```

Replace `<workflow-ref>` with the shared-workflow ref used by the app's normal
workflow. The manual entry point must be on the app's default branch to appear
in Actions; select the app branch to capture when starting the run. Checkout
and `app_path` refer to the calling app repository, not this shared repository.

Generation uses the same Ubuntu runner, app Node version file, npm lockfile,
Chromium installation, local preview, and optional safety checks as PR comparisons.
It fails if `backstop.config.js` is missing or invalid, rather than silently
skipping an explicitly requested generation. It does not run the production build
or deploy the app.

After a successful run:

1. Download the `backstop-reference-candidates-*` artifact and extract its tar.gz
   into a separate review directory. Capture metadata and logs are included in
   `backstop_data/ci/`.
2. Review the generated `backstop_data/reference/` images. Replace the app's
   reference directory with the reviewed set, including removal of obsolete
   images, and commit the change.
3. Rerun the app's PR workflow to compare against the reviewed references.

Failed generation uploads available logs as `backstop-reference-failure-*`, not
reference candidates. Artifacts are retained for 14 days.

Neither workflow commits or approves reference images automatically. Keep
reference captures and comparisons in the same environment; app-specific review
instructions belong in the app repository.
