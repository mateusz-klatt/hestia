import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { FIRST_PAUSE_MS, keepEventStream, LONGEST_PAUSE_MS } from "./event-stream";

class FakeEventSource extends EventTarget {
  static readonly CLOSED = 2;
  static all: FakeEventSource[] = [];
  readyState = 0;
  constructor(readonly url: string) {
    super();
    FakeEventSource.all.push(this);
  }
  open(): void {
    this.readyState = 1;
    this.dispatchEvent(new Event("open"));
  }
  fail(readyState: 0 | 2): void {
    this.readyState = readyState;
    this.dispatchEvent(new Event("error"));
  }
}

const streams = FakeEventSource.all;
const last = (): FakeEventSource => {
  const stream = streams.at(-1);
  if (stream === undefined) throw new Error("no stream");
  return stream;
};

function start() {
  const handlers = { onOpen: vi.fn(), onLost: vi.fn(), onMessage: vi.fn() };
  let asked = 0;
  keepEventStream(() => `/api/events?${String(++asked)}`, handlers);
  return handlers;
}

beforeEach(() => {
  streams.length = 0;
  vi.useFakeTimers();
  vi.stubGlobal("EventSource", FakeEventSource);
});

afterEach(() => {
  vi.useRealTimers();
  vi.unstubAllGlobals();
});

it("passes on what the stream reports", () => {
  const handlers = start();
  last().open();
  last().dispatchEvent(new MessageEvent("message", { data: "{}" }));
  expect(handlers.onOpen).toHaveBeenCalledOnce();
  expect(handlers.onMessage).toHaveBeenCalledExactlyOnceWith("{}");
  expect(handlers.onLost).not.toHaveBeenCalled();
});

it("leaves a lost connection to the browser", () => {
  const handlers = start();
  last().open();
  last().fail(0);
  vi.advanceTimersByTime(10 * LONGEST_PAUSE_MS);
  expect(handlers.onLost).toHaveBeenCalledOnce();
  expect(streams).toHaveLength(1);
});

it("opens a new stream after the browser gave up, and listens to it", () => {
  const handlers = start();
  last().open();
  last().fail(2);
  vi.advanceTimersByTime(FIRST_PAUSE_MS - 1);
  expect(streams).toHaveLength(1);
  vi.advanceTimersByTime(1);
  expect(streams.map((stream) => stream.url)).toEqual(["/api/events?1", "/api/events?2"]);
  last().open();
  last().dispatchEvent(new MessageEvent("message", { data: "after" }));
  expect(handlers.onOpen).toHaveBeenCalledTimes(2);
  expect(handlers.onMessage).toHaveBeenCalledExactlyOnceWith("after");
});

it("waits longer after each failure in a row, and starts over once it was connected", () => {
  start();
  for (const pause of [3_000, 6_000, 12_000, 24_000, 30_000, 30_000]) {
    const before = streams.length;
    last().fail(2);
    vi.advanceTimersByTime(pause - 1);
    expect(streams).toHaveLength(before);
    vi.advanceTimersByTime(1);
    expect(streams).toHaveLength(before + 1);
  }
  last().open();
  last().fail(2);
  const before = streams.length;
  vi.advanceTimersByTime(FIRST_PAUSE_MS);
  expect(streams).toHaveLength(before + 1);
});
