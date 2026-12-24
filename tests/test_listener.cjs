const assert = require("node:assert/strict");
const { BackButtonListener } = require("../out/test_build/controllerListener.js");

class FakeTimers {
  constructor() {
    this.now = 0;
    this.nextId = 1;
    this.tasks = new Map();
  }
  setTimeout(fn, ms) {
    const id = this.nextId++;
    this.tasks.set(id, { fn, at: this.now + ms });
    return id;
  }
  clearTimeout(id) {
    this.tasks.delete(id);
  }
  pendingCount() {
    return this.tasks.size;
  }
  advance(ms) {
    const target = this.now + ms;
    while (true) {
      let earliest = null;
      for (const [id, t] of this.tasks) {
        if (t.at <= target && (!earliest || t.at < earliest.t.at)) {
          earliest = { id, t };
        }
      }
      if (!earliest) break;
      this.now = earliest.t.at;
      this.tasks.delete(earliest.id);
      earliest.t.fn();
    }
    this.now = target;
  }
}

async function flushMicrotasks(n = 8) {
  for (let i = 0; i < n; i++) await Promise.resolve();
}

(async () => {
  // Test (1): Retry backoff + no infinite loop on pmc_state echo + "Back buttons unavailable"
  {
    const timers = new FakeTimers();
    const logs = [];
    const statuses = [];
    let attempts = 0;
    let listener;

    listener = new BackButtonListener(
      () => {},
      (level, msg) => {
        logs.push({ level, msg });
        // Simulate log_frontend_event emitting pmc_state -> start() called again
        void listener.start();
      },
      {
        timers,
        retryDelaysMs: [1000, 3000, 10000],
        findModule: async () => {
          attempts += 1;
          return null;
        },
        getIndices: () => [15],
        onStatusChange: (s) => statuses.push(s),
      }
    );

    await listener.start();
    await flushMicrotasks();
    assert.equal(attempts, 1, "first attempt should run once (not loop on pmc_state)");
    assert.equal(timers.pendingCount(), 1);
    assert.equal(listener.getStatus(), "idle");

    // Repeated pmc_state echoes during backoff must be ignored
    await listener.start();
    await listener.start();
    assert.equal(attempts, 1);

    // Backoff 1: 1000ms -> attempt 2
    timers.advance(999);
    await flushMicrotasks();
    assert.equal(attempts, 1);
    timers.advance(1);
    await flushMicrotasks();
    assert.equal(attempts, 2);

    // Backoff 2: 3000ms -> attempt 3
    timers.advance(3000);
    await flushMicrotasks();
    assert.equal(attempts, 3);

    // Backoff 3: 10000ms -> attempt 4 (exhausts retries -> unavailable)
    timers.advance(10000);
    await flushMicrotasks();
    assert.equal(attempts, 4);
    assert.equal(listener.getStatus(), "unavailable");
    assert.deepEqual(statuses, ["unavailable"]);
    assert.equal(timers.pendingCount(), 0);
    assert.ok(logs.some((l) => l.msg.includes("Back buttons unavailable")));

    // Further pmc_state echoes stay stopped
    await listener.start();
    timers.advance(60000);
    await flushMicrotasks();
    assert.equal(attempts, 4);

    // Toggling off -> on resets retries
    await listener.stop();
    assert.equal(listener.getStatus(), "idle");
    await listener.start();
    await flushMicrotasks();
    assert.equal(attempts, 5);
    console.log("TEST_1_RETRY_BACKOFF_PASSED");
  }

  // Test (4a): stop() then start() while initial findModule() is pending
  {
    const timers = new FakeTimers();
    let resolveFirst;
    let findCalls = 0;
    let activeRegs = 0;
    let activeFlows = 0;

    const sim = {
      RegisterForNotifyButtonStateChanged() {
        activeRegs += 1;
        let alive = true;
        return {
          unregister() {
            if (alive) {
              alive = false;
              activeRegs -= 1;
            }
          },
        };
      },
      async StartControllerStateFlow() {
        activeFlows += 1;
      },
      async EndControllerStateFlow() {
        activeFlows -= 1;
      },
    };

    const listener = new BackButtonListener(
      () => {},
      () => {},
      {
        timers,
        findModule: () => {
          findCalls += 1;
          if (findCalls === 1) {
            return new Promise((r) => {
              resolveFirst = () => r(sim);
            });
          }
          return Promise.resolve(sim);
        },
        getIndices: () => [15],
      }
    );

    const p1 = listener.start();
    await flushMicrotasks();
    const p2 = listener.stop();
    const p3 = listener.start();
    resolveFirst();
    await Promise.all([p1, p2, p3]);

    assert.equal(listener.getStatus(), "listening");
    assert.equal(activeRegs, 1);
    assert.equal(activeFlows, 1);
    await listener.stop();
    assert.equal(activeRegs, 0);
    assert.equal(activeFlows, 0);
    console.log("TEST_4A_RACE_FINDMODULE_PASSED");
  }

  // Test (4b): stop() then start() while StartControllerStateFlow() is pending
  {
    const timers = new FakeTimers();
    let resolveFirstFlow;
    let flowCall = 0;
    let activeRegs = 0;
    let activeFlows = 0;
    let lastCb = null;

    const sim = {
      RegisterForNotifyButtonStateChanged(cb) {
        activeRegs += 1;
        lastCb = cb;
        let alive = true;
        return {
          unregister() {
            if (alive) {
              alive = false;
              activeRegs -= 1;
              if (lastCb === cb) lastCb = null;
            }
          },
        };
      },
      StartControllerStateFlow() {
        flowCall += 1;
        if (flowCall === 1) {
          return new Promise((r) => {
            resolveFirstFlow = () => {
              activeFlows += 1;
              r({});
            };
          });
        }
        activeFlows += 1;
        return Promise.resolve({});
      },
      async EndControllerStateFlow() {
        activeFlows -= 1;
      },
    };

    const listener = new BackButtonListener(
      () => {},
      () => {},
      {
        timers,
        findModule: async () => sim,
        getIndices: () => [15],
      }
    );

    const p1 = listener.start();
    await flushMicrotasks();
    const p2 = listener.stop();
    const p3 = listener.start();
    resolveFirstFlow();
    await Promise.all([p1, p2, p3]);

    assert.equal(listener.getStatus(), "listening");
    assert.equal(activeRegs, 1);
    assert.equal(activeFlows, 1);
    assert.equal(typeof lastCb, "function");
    await listener.stop();
    assert.equal(activeRegs, 0);
    assert.equal(activeFlows, 0);
    console.log("TEST_4B_RACE_STATEFLOW_PASSED");
  }

  console.log("ALL_LISTENER_TESTS_PASSED");
})().catch((err) => {
  console.error(err);
  process.exit(1);
});
