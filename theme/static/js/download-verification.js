let downloadVerificationQueue = $.Deferred().resolve().promise();

function verifyDownload(url, retry) {
    const result = $.Deferred();
    const show = function () {
        const finished = $.Deferred();
        const modal = $('<div class="modal fade" tabindex="-1" role="dialog">' +
            '<div class="modal-dialog"><div class="modal-content">' +
            '<div class="modal-header"><button type="button" class="close" data-dismiss="modal">' +
            '&times;</button><h4 class="modal-title">Verify download</h4></div>' +
            '<div class="modal-body"><iframe title="Download verification" ' +
            'style="width:100%;height:520px;border:0"></iframe></div></div></div></div>');
        const frame = modal.find("iframe")[0];
        const verifyUrl = new URL("/django_s3/download/verify", window.location.origin);
        const downloadUrl = new URL(url, window.location.href);
        verifyUrl.searchParams.set("next", downloadUrl.pathname + downloadUrl.search);
        verifyUrl.searchParams.set("dialog", "1");
        if (retry) {
            verifyUrl.searchParams.set("retry", "1");
        }
        frame.src = verifyUrl.href;

        function receiveToken(event) {
            if (event.origin !== window.location.origin || event.source !== frame.contentWindow ||
                !event.data || event.data.type !== "hydroshare-download-recaptcha" ||
                typeof event.data.token !== "string" || !event.data.token) {
                return;
            }
            result.resolve(event.data.token);
            modal.modal("hide");
        }

        window.addEventListener("message", receiveToken);
        modal.on("hidden.bs.modal", function () {
            window.removeEventListener("message", receiveToken);
            modal.remove();
            if (result.state() === "pending") {
                result.reject({cancelled: true});
            }
            finished.resolve();
        });
        $("body").append(modal);
        modal.modal("show");
        return finished.promise();
    };
    downloadVerificationQueue = downloadVerificationQueue.then(show, show);
    return result.promise();
}

function requestDownloadTask(url, downloadUrlResponse) {
    const result = $.Deferred();
    function send(token) {
        const headers = token ? {"X-Recaptcha-Token": token} : {};
        if (downloadUrlResponse) {
            headers["X-Download-Response"] = "url";
        }
        $.ajax({type: "GET", url: url, headers: headers}).done(function (response) {
            result.resolve(response);
        }).fail(function (xhr) {
            const unavailable = xhr.getResponseHeader &&
                xhr.getResponseHeader("X-Download-Verification") === "unavailable";
            const retryAfter = xhr.getResponseHeader && xhr.getResponseHeader("Retry-After");
            if (xhr.status === 429 && retryAfter && !unavailable &&
                new URL(url, window.location.href).origin === window.location.origin) {
                verifyDownload(url, Boolean(token)).done(send).fail(function (error) {
                    result.reject(error);
                });
            } else {
                result.reject(xhr);
            }
        });
    }
    send();
    return result.promise();
}

function startFileDownload(url) {
    const parsedUrl = new URL(url, window.location.href);
    const isDownloadEndpoint = parsedUrl.origin === window.location.origin &&
        (/^\/django_(s3|irods)\/(rest_)?download\//.test(parsedUrl.pathname) ||
         /^\/resource\/[^/]+\/data\/contents\//.test(parsedUrl.pathname));
    const result = $.Deferred();

    function openDownload(downloadUrl) {
        $("<iframe>", {class: "temp-download-frame", title: "Download", src: downloadUrl})
            .hide().appendTo("body");
        result.resolve();
    }

    if (!isDownloadEndpoint) {
        openDownload(url);
    } else {
        requestDownloadTask(url, true).done(function (response) {
            if (!response || typeof response.download_url !== "string" || !response.download_url) {
                result.reject({responseText: "The server did not return a download URL."});
                return;
            }
            openDownload(response.download_url);
        }).fail(function (error) {
            result.reject(error);
        });
    }
    return result.promise();
}

function showDownloadError(title, xhr) {
    if (!xhr.cancelled) {
        const message = xhr.responseText || "The download could not be started. Please try again.";
        if (typeof display_error_message === "function" && $("#fb-alerts").length) {
            display_error_message(title, $("<div>").text(message).html());
        } else {
            window.alert(title + ": " + message);
        }
    }
}
