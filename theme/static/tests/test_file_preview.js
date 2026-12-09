QUnit.module("HSFilePreview");

QUnit.test("findRenderer matches by extension, case-insensitive", function (assert) {
  assert.equal(HSFilePreview.findRenderer("README.md").name, "markdown");
  assert.equal(HSFilePreview.findRenderer("notes.TXT").name, "text");
  assert.equal(HSFilePreview.findRenderer("Forms G-1450.PDF").name, "pdf");
  assert.equal(HSFilePreview.findRenderer("a.b.jpeg").name, "image");
});

QUnit.test("findRenderer returns null for unsupported or extensionless names", function (assert) {
  assert.strictEqual(HSFilePreview.findRenderer("Makefile"), null);
  assert.strictEqual(HSFilePreview.findRenderer(".gitignore"), null);
  assert.strictEqual(HSFilePreview.findRenderer("data.nc"), null);
});

QUnit.test("findRenderer reports the loader type", function (assert) {
  assert.equal(HSFilePreview.findRenderer("x.md").loader, "text");
  assert.equal(HSFilePreview.findRenderer("x.png").loader, "url");
});

QUnit.test("isTooLarge applies per-type limits", function (assert) {
  var text = HSFilePreview.findRenderer("x.txt");
  var pdf = HSFilePreview.findRenderer("x.pdf");
  assert.strictEqual(HSFilePreview.isTooLarge(text, 5 * 1024 * 1024), false);
  assert.strictEqual(HSFilePreview.isTooLarge(text, 5 * 1024 * 1024 + 1), true);
  assert.strictEqual(HSFilePreview.isTooLarge(pdf, 50 * 1024 * 1024), false);
  assert.strictEqual(HSFilePreview.isTooLarge(pdf, 50 * 1024 * 1024 + 1), true);
});

QUnit.test("renderMarkdown renders headings", function (assert) {
  assert.ok(HSFilePreview.renderMarkdown("# Hi").indexOf("<h1>Hi</h1>") !== -1);
});

QUnit.test("renderMarkdown strips page-altering style and form elements", function (assert) {
  var html = HSFilePreview.renderMarkdown("<style>body{display:none}</style><form><input><button>x</button></form>");
  assert.strictEqual(html.indexOf("<style"), -1);
  assert.strictEqual(html.indexOf("<form"), -1);
  assert.strictEqual(html.indexOf("<input"), -1);
  assert.strictEqual(html.indexOf("<button"), -1);
});

QUnit.test("renderMarkdown strips scripts and event handlers", function (assert) {
  var html = HSFilePreview.renderMarkdown("<img src=x onerror=alert(1)><script>alert(1)</script>");
  assert.strictEqual(html.indexOf("onerror"), -1);
  assert.strictEqual(html.indexOf("<script"), -1);
});
