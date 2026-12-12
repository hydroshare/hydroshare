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
});
