(function () {
    var handle = null;
    var modulePromise = null;

    function dialog() {
        return $("#timeseries-viewer-dialog");
    }

    function loadModule() {
        if (!modulePromise) {
            var cssUrl = dialog().attr("data-css-url");
            if (cssUrl && !document.querySelector("link[data-timeseries-viewer]")) {
                $("<link rel='stylesheet' data-timeseries-viewer>").attr("href", cssUrl).appendTo("head");
            }
            modulePromise = import(dialog().attr("data-module-url"));
        }
        return modulePromise;
    }

    function unmount() {
        if (handle) {
            handle.unmount();
            handle = null;
        }
        $("#timeseries-viewer-body").empty();
    }

    function open(resId, aggPath, fileName) {
        var modal = dialog();
        unmount();
        modal.find(".modal-title").text(fileName || aggPath);
        var body = $("#timeseries-viewer-body");
        body.append("<div class='timeseries-viewer-message'><i class='fa fa-spinner fa-pulse fa-2x fa-fw'></i></div>");
        modal.modal("show");

        loadModule().then(function (viewer) {
            body.empty();
            var el = $("<div></div>").appendTo(body)[0];
            handle = viewer.mountTimeseriesViewer(el, {
                source: viewer.hydroshareSource({resId: resId, aggPath: aggPath}),
                title: fileName || aggPath
            });
        }).catch(function (error) {
            modulePromise = null;
            console.error(error);
            body.empty().append($("<p class='timeseries-viewer-message'></p>").text("Could not load the time series viewer."));
        });
    }

    $(document).ready(function () {
        dialog().on("hidden.bs.modal", unmount);
    });

    window.openTimeseriesViewer = open;
})();
