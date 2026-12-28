// Right after connecting: which cameras ClearPath may use, and how they are doing.
import { $, say } from "./app.js";
import { cameraRow, ringCameras } from "./ring-cameras.js";

try {
  const cameras = await ringCameras();
  $("devices").append(...cameras.map((camera) => cameraRow(camera)));
  $("none").hidden = cameras.length > 0;
} catch (error) {
  say(error.message, ""); // setup asks again
}
$("finding").hidden = true;
