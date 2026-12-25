const assert = require("node:assert/strict");
const test = require("node:test");
const { selectPermissions } = require("../desktop/permissions");

for (const [responses, mode] of [
  [[0], "auto"], [[1], "ask"], [[2, 1], "full"], [[2, 0], null], [[3], null], [[-1], null],
]) {
  test("Freehand permission dialog " + responses.join(", "), async () => {
    const dialog = {
      async showMessageBox(options) {
        assert.equal(options.defaultId, 0);
        assert.notEqual(options.buttons[options.cancelId], "完全访问");
        assert.ok(responses.length);
        return { response: responses.shift() };
      },
    };
    assert.equal(await selectPermissions(dialog), mode);
    assert.equal(responses.length, 0);
  });
}
