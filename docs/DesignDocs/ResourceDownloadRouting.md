# Design: Consolidate resource content downloads

**Status:** Implemented; deployed-service `hsclient` smoke test pending
**Issue:** [hydroshare#6633](https://github.com/hydroshare/hydroshare/issues/6633)
**Related work:** Part of #6620; blocks #6622

## Goal

Route file, folder, and aggregation downloads requested through canonical
`/resource/<id>/data/contents/...` URLs through `django_s3.views.download()`.
That view should be the only place that creates download zip tasks, so download
budgets and zip/bag accounting can be implemented consistently there.

The change must preserve the website experience, REST behavior, anonymous
downloads of public resources, and compatibility with `hsclient`.

## Current behavior

The canonical resource-file URLs are published in resource maps and are used by
scripted clients as well as the website. `file_download_url_mapper()` currently
authorizes the request and checks whether the requested path is a directory. It
queues its own `create_temp_zip` task for folders, aggregations, and explicit
`zipped=true` requests, returning a task response directly. For a non-zip file,
it redirects using the storage URL helper.

The storage URL helper targets `rest_download`. That endpoint wraps
`download()`, which separately handles authorization, directory zipping,
aggregation zipping, bag creation, task notifications, and presigned-storage
redirects. Its asynchronous zip output is stored under a `zips/...` or
`tmp/...` path and exposed as a `rest_download` URL.

The relevant implementation is in [hs_core/views/__init__.py](../../hs_core/views/__init__.py),
[django_s3/views.py](../../django_s3/views.py), and
[django_s3/storage.py](../../django_s3/storage.py).

## Proposed flow

1. Keep the canonical `/resource/...` URLs unchanged.
2. Make `file_download_url_mapper()` a routing-only redirect to
   `rest_download` for both regular and zipped requests. Pass the original
   `zipped` and `aggregation` query values through the existing
   `istorage.url()` helper using a new `S3Storage` instance. Do not fetch the
   resource in the mapper. `download()` is the sole authorization boundary;
   the mapper must not deny a request based on resource existence or caller
   permissions.
3. Remove the mapper's directory check and its zip-task/task-notification
   branch. It must not call `create_temp_zip`.
4. Leave path interpretation and download work in `download()`. In particular,
   folders continue to zip automatically, `zipped=true` continues to zip
   single files, and `aggregation=true` continues to select and include the
   aggregation metadata.
5. Keep the existing website task-notification handling in `download()`.
   The mapper redirect should not create a second task or alter the navbar's
   `zip download` notification flow.

The mapper currently supplies the resource ID as part of the path sent to
`istorage.url()`. `download()` derives the aggregation name from that path when
`aggregation=true`; it should not need a separate mapper-provided aggregation
name.

## Compatibility considerations

- **Response path:** mapper-created zip responses currently report a bare
  `tmp/<uuid>.zip` path. `download()` reports a routable
  `/django_s3/rest_download/...` path. No consumers of the bare path are known;
  use the routable `rest_download` URL.
- **`hsclient`:** its current
  [aggregation download implementation](https://github.com/hydroshare/hsclient/blob/master/hsclient/hydroshare.py#L260-L267)
  calls `django_irods/rest_download` directly with
  `zipped=true&aggregation=true`, then consumes the asynchronous zip through
  its session download helper. It does not depend on the mapper's zip-task
  branch. Verify the supported `hsclient` version against the changed server
  response with a deployed-service smoke test.
- **Other clients:** canonical resource-file URLs are embedded in resource
  maps and used by external scripts and integrations. Keep those URLs stable
  and verify that clients following their redirect still reach the file or
  async task result.
- **Authorization and missing resources:** preserve the distinction between a
  missing resource (404) and a resource the caller cannot view (401). Exercise
  both through the canonical URL and the direct `rest_download` route.
  The mapper does not resolve or authorize the resource; these responses come
  from `download()`.
- **Authentication context:** the current views distinguish website task
  notifications from API JSON using request metadata. Verify that redirecting
  through `rest_download` preserves the browser session/navbar behavior and
  the API JSON response for requests without a CSRF cookie.

## Validation plan

Focused tests cover:

| Request | Expected result |
|---|---|
| Single file through canonical URL | Redirect to `rest_download`, then presigned file redirect |
| Folder through canonical URL | One async zip task from `download()`; zip is downloadable |
| Single file with `zipped=true` | One async zip task; `download_path` is a routable rest-download URL |
| Aggregation with `aggregation=true` | Correct aggregation zip and metadata, including aggregation paths with spaces |
| Same cases through REST API | Existing REST download behavior remains functional |
| `hsclient` aggregation download | Deployed-service smoke test pending |
| Website zip download | Existing navbar notification and browser download flow remains unchanged |
| Anonymous public / authenticated resource | Both remain supported |
| Missing / unauthorized resource | 404 / 401 behavior remains clear and consistent |

Tests should also establish that the canonical mapper no longer queues
`create_temp_zip` and that all resource download zip tasks are queued by
`download()`.

The focused local test modules passed (10 tests):

```text
docker exec hydroshare python manage.py test hs_core.tests.api.rest.test_folder_download_zip hs_core.tests.api.views.test_aggregation_zip_download --noinput
```

Run the `hsclient` compatibility check as a deployed-service smoke test; the
repository test suite alone is not the validation for that client.
