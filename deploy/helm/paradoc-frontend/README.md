# paradoc-frontend Helm chart

Optional sub-chart for the adapy helm chart. Serves compiled paradoc
bundles from S3 (via `obstore`) or a mounted PVC.

The chart is gated by `enabled: false` so adopting projects opt in.
Add it to the parent chart's `Chart.yaml`:

```yaml
dependencies:
  - name: paradoc-frontend
    version: "*"
    repository: "file://../paradoc-frontend"
    condition: paradoc-frontend.enabled
```

Then in the parent `values.yaml`:

```yaml
paradoc-frontend:
  enabled: true
  bundle:
    source: s3
    s3Url: s3://my-bucket/reports
  s3:
    existingSecret: paradoc-s3-creds
    region: eu-north-1
```

## User

The image runs as uid and gid 10001, without privileges, and the chart makes a mounted volume writable for that
group (`podSecurityContext`, `securityContext`). A folder mounted without the chart must be writable for it
(`chown -R 10001:10001 <folder>`). Without root, `service.port` below 1024 may not work, depending on the cluster.
To run as root, as before:

```yaml
paradoc-frontend:
  podSecurityContext:
    runAsNonRoot: false
    runAsUser: 0
    runAsGroup: 0
  securityContext:
    capabilities:
      drop: []
```

## Uploads

`upload.maxFileMb` is the largest file that `paradoc publish` can upload, 200 MB by default
(`PARADOC_MAX_UPLOAD_MB` without the chart; a value that is no whole number from 1 to 10240 keeps the server from
starting). Files go through the server a piece at a time, in both directions, so a higher limit needs no more
memory. Up to 8 uploads run at once, and more wait for their turn.

A publish goes live in one step. `paradoc publish` uploads the files as a version of their own, which nobody reads
yet, and then asks the server to make it live. Until then, and when it breaks off, readers get the version before.

- Each version is a folder in the document, `.versions/<id>/`, on the volume and in the bucket alike. The
  document's own `manifest.json` names the live one. It is the one file that a publish replaces.
- A reader who asks with `?version=<id>`, the id from the `X-Paradoc-Version` header of the document's manifest, gets
  that version until it is removed, and then the status 410. Without it, the answer is from the live version. The web
  reader does so: an open page stays on the version it opened, and offers to load the live one when its own is gone.
- **A replaced version stays for 24 hours**, and so does an upload that was never finished, after its last file. The
  next publish of that document after this time removes them, so plan space for the versions of a day. A bucket needs
  no lifecycle rule for them, and must not have one: it can't tell which version is live.
- Deleting a document removes all its versions.
- An older `paradoc publish` still works, and still makes each file live as it arrives. The new one does the same with
  an older server, and says so.
- Several server processes may share one storage. For a volume its file system must have file locks, and for a bucket
  the storage must have conditional writes (`If-Match`, `If-None-Match`). Without them, only one server process may
  change the documents.

**A document published this way doesn't open on an older server.** To go back to one, publish the document again
with the older `paradoc publish` once the older server runs. A document that was first published by an older client
may show that old content until then. The older server doesn't know the folder `.versions` and leaves it as it is.
Delete the document before you publish it again, and nothing of the folder stays.

What the chart does not set up:

- **A proxy in front of the server** (ingress, load balancer, CDN) can have a limit of its own, often far below
  200 MB: ingress-nginx refuses more than 1 MB unless
  `nginx.ingress.kubernetes.io/proxy-body-size: 200m` is set. Its limits for the time of a request count too, as
  a large file takes a while on a slow connection. ingress-nginx also stores each upload on its own disk first,
  unless `nginx.ingress.kubernetes.io/proxy-request-buffering: "off"` is set.
- **A lifecycle rule on the bucket** (`bundle.source: s3`) that ends unfinished multipart uploads after a day
  (`AbortIncompleteMultipartUpload` with `DaysAfterInitiation: 1`). The server removes the parts of an upload that
  fails or is ended by a normal stop. Those of a server that was killed stay, cost storage, and don't show in a
  listing of the bucket; nothing but such a rule removes them.
- **Free space for the uploads under way** (`bundle.source: local`): up to 8 times `upload.maxFileMb`, on top of the
  documents and their versions. They are kept in the folder `.uploads` at the root of the volume until they are complete. The server
  removes what a killed one left there after an hour, at its next start or upload.

With `bundle.source: s3` the server keeps copies of the documents' databases (`paradoc.sqlite`) in `/tmp`, so the
node needs room for those.

## Auth

The default policy trusts upstream ingress headers
(`X-Auth-Request-User`). For belt-and-braces, set `auth.requireAuth: true`
to reject requests without an authenticated principal at the app layer
too.
