(function () {
    var MB = 1024 * 1024;
    var TEXT_LIMIT = 5 * MB;
    var BINARY_LIMIT = 50 * MB;

    var MESSAGES = {
        unsupported: "No preview available for this file type.",
        tooLarge: "This file is too large to preview.",
        failed: "Could not load a preview of this file."
    };

    var renderers = [
        {
            name: "markdown",
            loader: "text",
            maxBytes: TEXT_LIMIT,
            extensions: ["md", "markdown", "mdown"]
        },
        {
            name: "text",
            loader: "text",
            maxBytes: TEXT_LIMIT,
            extensions: ["txt", "log", "csv", "tsv", "json", "yaml", "yml", "xml",
                "js", "ts", "py", "r", "sql", "sh", "css", "scss", "html"]
        },
        {
            name: "image",
            loader: "url",
            maxBytes: BINARY_LIMIT,
            extensions: ["png", "jpg", "jpeg", "gif", "webp", "svg", "bmp"]
        },
        {
            name: "pdf",
            loader: "url",
            maxBytes: BINARY_LIMIT,
            extensions: ["pdf"]
        }
    ];

    function extensionOf(fileName) {
        var name = fileName || "";
        var dot = name.lastIndexOf(".");
        return dot > 0 ? name.slice(dot + 1).toLowerCase() : "";
    }

    function findRenderer(fileName) {
        var ext = extensionOf(fileName);
        if (!ext) {
            return null;
        }
        for (var i = 0; i < renderers.length; i++) {
            if (renderers[i].extensions.indexOf(ext) !== -1) {
                return renderers[i];
            }
        }
        return null;
    }

    function isTooLarge(renderer, sizeBytes) {
        return sizeBytes > renderer.maxBytes;
    }

    var markdown = null;

    function renderMarkdown(source) {
        if (!markdown) {
            markdown = window.markdownit({linkify: true, typographer: true, breaks: true, html: true});
        }
        return window.DOMPurify.sanitize(markdown.render(source || ""), {
            FORBID_TAGS: ["style", "form", "input", "button", "textarea", "select"]
        });
    }

    var requestId = 0;
    var objectUrl = null;
    var activeFile = null;

    function body() {
        return $("#file-preview-body");
    }

    function releaseObjectUrl() {
        if (objectUrl) {
            URL.revokeObjectURL(objectUrl);
            objectUrl = null;
        }
    }

    function showMessage(text) {
        body().empty().append($("<p class='file-preview-message'></p>").text(text));
    }

    function showLoading() {
        body().empty().append(
            "<div class='file-preview-message'><i class='fa fa-spinner fa-pulse fa-2x fa-fw'></i>" +
            "<p>Loading preview...</p></div>"
        );
    }

    // Storage may serve a generic Content-Type that the viewers reject
    function typedBlob(blob, fileName) {
        var ext = extensionOf(fileName);
        if (ext === "pdf") {
            return new Blob([blob], {type: "application/pdf"});
        }
        if (ext === "svg") {
            return new Blob([blob], {type: "image/svg+xml"});
        }
        return blob;
    }

    function render(renderer, content, fileName) {
        var container = body().empty();
        if (renderer.name === "markdown") {
            container.append($("<div class='file-preview-markdown'></div>").html(renderMarkdown(content)));
        }
        else if (renderer.name === "text") {
            container.append($("<pre class='file-preview-text'></pre>").text(content));
        }
        else {
            objectUrl = URL.createObjectURL(typedBlob(content, fileName));
            if (renderer.name === "image") {
                container.append(
                    $("<div class='file-preview-image'></div>").append($("<img>").attr({src: objectUrl, alt: fileName}))
                );
            }
            else {
                container.append($("<iframe class='file-preview-pdf'></iframe>").attr({src: objectUrl, title: fileName}));
            }
        }
    }

    function open(file) {
        var current = ++requestId;
        var renderer = findRenderer(file.name);
        var dialog = $("#file-preview-dialog");

        activeFile = file;
        releaseObjectUrl();
        dialog.find(".file-preview-name").text(file.name);
        showLoading();
        dialog.modal("show");

        if (!renderer) {
            showMessage(MESSAGES.unsupported);
            return;
        }
        if (isTooLarge(renderer, file.size)) {
            showMessage(MESSAGES.tooLarge);
            return;
        }

        fetch(file.url).then(function (response) {
            if (!response.ok) {
                throw new Error(response.status);
            }
            return renderer.loader === "text" ? response.text() : response.blob();
        }).then(function (content) {
            if (current === requestId) {
                render(renderer, content, file.name);
            }
        }).catch(function () {
            if (current === requestId) {
                showMessage(MESSAGES.failed);
            }
        });
    }

    $(document).ready(function () {
        var dialog = $("#file-preview-dialog");

        dialog.on("hidden.bs.modal", function () {
            requestId++;
            activeFile = null;
            body().empty();
            releaseObjectUrl();
        });

        dialog.find(".file-preview-download").on("click", function () {
            var file = activeFile;
            dialog.modal("hide");
            if (file) {
                file.download();
            }
        });
    });

    window.HSFilePreview = {
        findRenderer: findRenderer,
        isTooLarge: isTooLarge,
        renderMarkdown: renderMarkdown,
        open: open
    };
})();
