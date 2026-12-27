import { expect, it, vi } from "vitest";

import type { DeviceInfo } from "./api/types";
import { device } from "./fixtures";
import { createSeenDevices, type SeenDevices } from "./seen-devices";

interface Answer { devices: Record<string, DeviceInfo> }

const named = (names: Record<string, string>): Answer => ({
  devices: Object.fromEntries(Object.entries(names).map(([node, name]) => [node, device({ name })])),
});
const namesIn = (seen: SeenDevices): Record<string, unknown> =>
  Object.fromEntries(Object.entries(seen.devices).map(([node, info]) => [node, info.name]));

it("keeps a device that a later answer doesn't have, and takes a new name", async () => {
  const onAnswer = vi.fn();
  const seen = createSeenDevices(onAnswer);
  await seen.remembering(() => Promise.resolve(named({ "5": "Desk", "9": "Lamp" })))();
  await seen.remembering(() => Promise.resolve(named({ "5": "Table" })))();
  expect(namesIn(seen)).toEqual({ "5": "Table", "9": "Lamp" });
  expect(onAnswer).toHaveBeenCalledTimes(2);
});

it("takes only what nobody knew from an older answer that comes last", async () => {
  const seen = createSeenDevices(() => undefined);
  const answers: ((answer: Answer) => void)[] = [];
  const load = (): Promise<Answer> => new Promise((resolve) => { answers.push(resolve); });
  const older = seen.remembering(load)(); // a snapshot and a list, for example: they share the order
  const newer = seen.remembering(load)();
  answers[1]?.(named({ "9": "New lamp" }));
  await newer;
  answers[0]?.(named({ "9": "Old lamp", "11": "Fan" }));
  await older;
  expect(namesIn(seen)).toEqual({ "9": "New lamp", "11": "Fan" });
});

it("hands every answer on, and a failed request changes nothing", async () => {
  const onAnswer = vi.fn();
  const seen = createSeenDevices(onAnswer);
  const answer = named({ "5": "Desk" });
  expect(await seen.remembering(() => Promise.resolve(answer))()).toBe(answer);
  onAnswer.mockClear();
  expect(await seen.remembering(() => Promise.resolve<Answer | null>(null))()).toBeNull();
  expect(namesIn(seen)).toEqual({ "5": "Desk" });
  expect(onAnswer).not.toHaveBeenCalled();
});
