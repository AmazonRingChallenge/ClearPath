// The cameras as Ring knows them right now: what they are called there, and what keeps pictures from arriving.
import { api, element, icon, t, tag } from "./app.js";

export const ringCameras = async () => (await api("/api/cameras/ring")).cameras;

/** Whether it's online, and for each setting in the way: what's wrong, why it matters, where to change it. */
export function condition({ online, encrypted, motion_off }) {
  const problems = [
    online === false && t("This camera is offline, so ClearPath gets no pictures from it. Check its connection in the Ring app."),
    encrypted && t("End-to-end encryption is on, so ClearPath can't read this camera's pictures. Turn it off in the Ring app: Control Center, Video Encryption. Or use another camera."),
    motion_off && t("Motion detection is off, so ClearPath never hears that it's time to check. Turn it on in the Ring app: Device Settings, Motion Settings."),
  ].filter(Boolean);
  return [
    ...(online === null ? [] : [online ? tag(t("Online"), "check") : tag(t("Offline"), "alert", "attention")]),
    ...problems.map((text) => element("span", { className: "hint" }, text)),
  ];
}

export function cameraRow(camera, ...more) {
  const text = element("span", {}, element("strong", {}, camera.name), ...condition(camera));
  return element("li", { className: camera.online === false ? "row offline" : "row" }, icon("camera"), text, ...more);
}
