QUnit.module("Download verification", function (hooks) {
    let originalAjax;
    let originalVerify;

    hooks.beforeEach(function () {
        originalAjax = $.ajax;
        originalVerify = window.verifyDownload;
    });

    hooks.afterEach(function () {
        $.ajax = originalAjax;
        window.verifyDownload = originalVerify;
    });

    QUnit.test("retries an exhausted download once a challenge is completed", function (assert) {
        const done = assert.async();
        const requests = [];
        $.ajax = function (options) {
            requests.push(options);
            return requests.length === 1
                ? $.Deferred().reject({
                    status: 429,
                    getResponseHeader: function (name) { return name === "Retry-After" ? "10" : null; }
                }).promise()
                : $.Deferred().resolve({id: "task"}).promise();
        };
        window.verifyDownload = function (url) {
            assert.strictEqual(url, "/django_s3/download/bags/resource.zip");
            return $.Deferred().resolve("test-token").promise();
        };
        requestDownloadTask("/django_s3/download/bags/resource.zip").done(function (task) {
            assert.strictEqual(task.id, "task");
            assert.strictEqual(requests.length, 2);
            assert.strictEqual(requests[1].headers["X-Recaptcha-Token"], "test-token");
            done();
        });
    });

    QUnit.test("surfaces an oversized download without showing a challenge", function (assert) {
        const done = assert.async();
        $.ajax = function () {
            return $.Deferred().reject({
                status: 429,
                getResponseHeader: function () { return null; }
            }).promise();
        };
        window.verifyDownload = function () {
            assert.ok(false, "Unexpected challenge");
        };
        requestDownloadTask("/django_s3/download/bags/resource.zip").fail(function (error) {
            assert.strictEqual(error.status, 429);
            done();
        });
    });

    QUnit.test("surfaces an exhausted budget when verification is not configured", function (assert) {
        const done = assert.async();
        $.ajax = function () {
            return $.Deferred().reject({
                status: 429,
                getResponseHeader: function (name) {
                    return name === "Retry-After" ? "10" : "unavailable";
                }
            }).promise();
        };
        window.verifyDownload = function () {
            assert.ok(false, "Unexpected challenge");
        };
        requestDownloadTask("/django_s3/download/bags/resource.zip").fail(function (error) {
            assert.strictEqual(error.status, 429);
            done();
        });
    });

    QUnit.test("downloads a file after verification using the returned URL", function (assert) {
        const done = assert.async();
        const requests = [];
        $.ajax = function (options) {
            requests.push(options);
            return requests.length === 1
                ? $.Deferred().reject({
                    status: 429,
                    getResponseHeader: function (name) { return name === "Retry-After" ? "10" : null; }
                }).promise()
                : $.Deferred().resolve({download_url: "about:blank#signed"}).promise();
        };
        window.verifyDownload = function () {
            return $.Deferred().resolve("test-token").promise();
        };
        startFileDownload("/django_s3/rest_download/resource/data/contents/file?version=1").done(function () {
            assert.strictEqual(requests[1].headers["X-Recaptcha-Token"], "test-token");
            assert.strictEqual(requests[1].headers["X-Download-Response"], "url");
            const frame = $(".temp-download-frame").last();
            assert.strictEqual(frame.attr("src"), "about:blank#signed");
            frame.remove();
            done();
        });
    });

    QUnit.test("opens an already signed download without an AJAX request", function (assert) {
        $.ajax = function () {
            assert.ok(false, "Unexpected AJAX request");
        };
        startFileDownload("about:blank#signed").done(function () {
            const frame = $(".temp-download-frame").last();
            assert.strictEqual(frame.attr("src"), "about:blank#signed");
            frame.remove();
        });
    });

    QUnit.test("the modal accepts a token only from its verification frame", function (assert) {
        const done = assert.async();
        const result = verifyDownload("/django_s3/rest_download/resource/data/contents/file");
        const modal = $(".modal").has('iframe[title="Download verification"]').last();
        const frame = modal.find("iframe")[0];
        let token;
        result.done(function (value) { token = value; });
        modal.on("hidden.bs.modal", function () {
            assert.strictEqual(token, "valid-token");
            done();
        });
        window.dispatchEvent(new MessageEvent("message", {
            origin: window.location.origin,
            source: window,
            data: {type: "hydroshare-download-recaptcha", token: "wrong-source"}
        }));
        assert.strictEqual(result.state(), "pending");
        window.dispatchEvent(new MessageEvent("message", {
            origin: window.location.origin,
            source: frame.contentWindow,
            data: {type: "hydroshare-download-recaptcha", token: "valid-token"}
        }));
    });

    QUnit.test("rejects an invalid file response instead of starting a download", function (assert) {
        const done = assert.async();
        $.ajax = function () {
            return $.Deferred().resolve({id: "unexpected-task"}).promise();
        };
        startFileDownload("/django_s3/rest_download/zips/date/id/resource/file.zip").fail(function (error) {
            assert.strictEqual(error.responseText, "The server did not return a download URL.");
            done();
        });
    });
});
