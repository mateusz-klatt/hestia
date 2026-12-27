import type { DeviceInfo } from "./api/types";

type Devices = Record<string, DeviceInfo>;
type Load<T> = () => Promise<T | null>;

export interface SeenDevices {
  /** All devices from the answers so far, each as the newest request described it. */
  devices: Devices;
  /** The same request, but the devices in its answers are remembered too. */
  remembering: <T extends { devices: Devices }>(load: Load<T>) => Load<T>;
}

/**
 * The devices the page has seen. Rules and older log entries also name those that are hidden now.
 * Requests can overlap: an older answer that comes last adds devices nobody knew, but brings no old name back.
 */
export function createSeenDevices(onAnswer: () => void): SeenDevices {
  const devices: Devices = {};
  const seenIn = new Map<string, number>(); // node -> the request its entry came from
  let requests = 0;
  return {
    devices,
    remembering: (load) => async () => {
      const request = ++requests;
      const answer = await load();
      if (answer === null) return null;
      for (const [node, info] of Object.entries(answer.devices)) {
        if (request < (seenIn.get(node) ?? 0)) continue;
        seenIn.set(node, request);
        devices[node] = info;
      }
      onAnswer();
      return answer;
    },
  };
}
