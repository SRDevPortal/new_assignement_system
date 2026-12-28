const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");

function fixture(clock = Date) {
    const calls = [];
    let events;
    const frappe = {ui: {form: {on: (_, handlers) => { events = handlers; }}},
        call: options => calls.push(options)};
    vm.runInNewContext(fs.readFileSync(__dirname + "/../public/js/rule_form.js", "utf8"), {frappe, Date: clock});
    const frm = {doc: {}, fields_dict: {}};
    return {events, frm, calls, frappe};
}

test("double click shares one pending request and permits retry after rejection", async () => {
    const {events, frm} = fixture();
    let attempts = 0;
    frm.save = async () => { if (++attempts === 1) throw new Error("busy"); };
    events.setup(frm);
    const first = frm.save();
    assert.equal(frm.save(), first);
    await assert.rejects(first, /busy/);
    await frm.save();
    assert.equal(attempts, 2);
});

test("out of order responses do not populate the wrong team", () => {
    const {events, frm, calls} = fixture();
    frm.doc.team = "A";
    events.team(frm);
    frm.doc.team = "B";
    events.team(frm);
    calls[1].callback({message: ["B1"]});
    calls[0].callback({message: ["A1"]});
    assert.deepEqual(frm._nas_team_members, ["B1"]);
});

test("unsettled validation allows retry but late completion cannot unlock a newer save", async () => {
    let time = 0;
    const {events, frm, frappe} = fixture({now: () => time});
    const resolve = [];
    frm.save = () => new Promise(done => resolve.push(done));
    events.setup(frm);
    const first = frm.save();
    await Promise.resolve();
    time = 3000;
    frappe.ui.form.is_saving = true;
    assert.equal(frm.save(), first);
    frappe.ui.form.is_saving = false;
    const retry = frm.save();
    assert.notEqual(retry, first);
    resolve[0]();
    await first;
    assert.equal(frm.save(), retry);
    resolve[1]();
    await retry;
    assert.equal(resolve.length, 2);
});
