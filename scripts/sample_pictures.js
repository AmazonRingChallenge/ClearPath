// Draws the pictures of the sample home (backend/clearpath/sample.py). Needs Playwright with Chromium:
//   node scripts/sample_pictures.js
const path = require("path");
const { chromium } = require("playwright");

const OUT = path.join(__dirname, "..", "backend", "clearpath", "sample_pictures");
const W = 1280, H = 720;

/** A room seen from above the door: back wall from x1 to x2, its floor line at y. */
function room({ x1, x2, top, y, wall, side, floor, plank }, back, front) {
  const boards = [];
  const middle = (x1 + x2) / 2;
  for (let i = -26; i <= 26; i++) {
    const far = middle + (i * (x2 - x1)) / 12, near = middle + i * 118;
    boards.push(`<line x1="${far}" y1="${y}" x2="${near}" y2="${H}" stroke="${plank}" stroke-width="2.5" opacity=".55"/>`);
  }
  for (let i = 0; i < 26; i++) {
    const depth = ((i * 37) % 100) / 100, at = y + (H - y) * depth * depth, lane = -9 + ((i * 7) % 18);
    const x = (k) => middle + k * ((x2 - x1) / 12 + (118 - (x2 - x1) / 12) * ((at - y) / (H - y)));
    boards.push(`<line x1="${x(lane)}" y1="${at}" x2="${x(lane + 1)}" y2="${at}" stroke="${plank}" stroke-width="2.5" opacity=".6"/>`);
  }
  return `
  <defs>
    <linearGradient id="floor" x1="0" y1="0" x2="0" y2="1"><stop offset="0" stop-color="${floor[0]}"/><stop offset="1" stop-color="${floor[1]}"/></linearGradient>
    <linearGradient id="left"><stop offset="0" stop-color="${side[0]}"/><stop offset="1" stop-color="${side[1]}"/></linearGradient>
    <linearGradient id="right"><stop offset="0" stop-color="${side[1]}"/><stop offset="1" stop-color="${side[0]}"/></linearGradient>
    <radialGradient id="light" cx=".5" cy=".42" r=".75"><stop offset=".35" stop-color="#fff" stop-opacity=".16"/><stop offset="1" stop-color="#1a120a" stop-opacity=".5"/></radialGradient>
    <filter id="soft"><feGaussianBlur stdDeviation="11"/></filter>
    <filter id="grain"><feTurbulence type="fractalNoise" baseFrequency=".9" numOctaves="2" seed="4"/><feColorMatrix values="0 0 0 0 .5  0 0 0 0 .5  0 0 0 0 .5  0 0 0 .5 0"/></filter>
  </defs>
  <rect width="${W}" height="${H}" fill="#e8e2d6"/>
  <polygon points="0,${H} ${W},${H} ${W},640 ${x2},${y} ${x1},${y} 0,640" fill="url(#floor)"/>
  <clipPath id="onfloor"><polygon points="0,${H} ${W},${H} ${W},640 ${x2},${y} ${x1},${y} 0,640"/></clipPath>
  <g clip-path="url(#onfloor)">${boards.join("")}</g>
  <polygon points="0,0 ${x1},${top} ${x1},${y} 0,640" fill="url(#left)"/>
  <polygon points="${W},0 ${x2},${top} ${x2},${y} ${W},640" fill="url(#right)"/>
  <rect x="${x1}" y="${top}" width="${x2 - x1}" height="${y - top}" fill="${wall}"/>
  <polygon points="0,0 ${W},0 ${x2},${top} ${x1},${top}" fill="#f3efe7"/>
  <path d="M0 640L${x1} ${y}H${x2}L${W} 640" fill="none" stroke="#fbf8f2" stroke-width="13"/>
  ${back}${front}
  <rect width="${W}" height="${H}" fill="url(#light)"/>`;
}

const shadow = (cx, cy, rx, ry) => `<ellipse cx="${cx}" cy="${cy}" rx="${rx}" ry="${ry}" fill="#1c1007" opacity=".5" filter="url(#soft)"/>`;

const HALL = { x1: 470, x2: 810, top: 78, y: 300, wall: "#dcd3c2", side: ["#b9ad98", "#d5cbb9"], floor: ["#a87c50", "#c1935f"], plank: "#75502f" };
const hallway = `
  <rect x="580" y="112" width="120" height="188" fill="#8b6544"/><rect x="592" y="126" width="96" height="72" fill="#7a5638"/>
  <rect x="592" y="210" width="96" height="78" fill="#7a5638"/><circle cx="684" cy="206" r="5" fill="#e6c469"/>
  <polygon points="130,150 300,178 300,330 130,352" fill="#6d513a"/><polygon points="146,170 286,192 286,316 146,334" fill="#92aeb4"/>
  <polygon points="1000,196 1110,176 1110,330 1000,322" fill="#f4eee1" stroke="#6d513a" stroke-width="7"/>
  <path d="M1015 305l28-52 20 30 14-20 22 46z" fill="#7d9a74"/>`;
const box = `${shadow(700, 566, 150, 34)}
  <polygon points="560,440 700,462 700,592 560,556" fill="#a8763f"/><polygon points="700,462 826,430 826,548 700,592" fill="#c08c50"/>
  <polygon points="560,440 684,412 826,430 700,462" fill="#d7a869"/><polygon points="616,427 636,423 770,444 750,450" fill="#ead0a0"/>
  <polygon points="750,450 770,444 770,480 750,486" fill="#e0c18b"/>`;

const KITCHEN = { x1: 330, x2: 950, top: 70, y: 286, wall: "#cfd8d2", side: ["#a9b5ae", "#c6d0c9"], floor: ["#b7b2a7", "#d3cec3"], plank: "#8f8a80" };
const kitchen = `
  <rect x="520" y="96" width="240" height="104" fill="#bfe0ee" stroke="#f7f4ed" stroke-width="10"/><line x1="640" y1="96" x2="640" y2="200" stroke="#f7f4ed" stroke-width="7"/>
  <rect x="330" y="222" width="620" height="74" fill="#6e8790"/><rect x="330" y="212" width="620" height="13" fill="#efe9dd"/>
  <path d="M454 225v70M578 225v70M702 225v70M826 225v70" stroke="#53686f" stroke-width="3"/>
  <polygon points="0,372 330,222 330,296 0,640" fill="#5d757e"/><polygon points="0,352 330,210 380,212 118,372 0,402" fill="#e6dfd1"/>
  <polygon points="950,120 1120,84 1120,470 950,330" fill="#e3e6e6"/><polygon points="1120,84 1190,70 1190,520 1120,470" fill="#c6cbcc"/>
  <path d="M950 206L1120 226" stroke="#aab1b3" stroke-width="4"/>`;

const label = `<rect width="${W}" height="44" fill="#000" opacity=".5"/><text x="20" y="31" font-family="sans-serif" font-size="24" fill="#fff">Sample picture</text>`;
const evening = `<rect width="${W}" height="${H}" fill="#1b1430" opacity=".42"/>`;

const PICTURES = {
  "hallway-clear": room(HALL, hallway, ""),
  "hallway-evening": room(HALL, hallway, "") + evening,
  "hallway-box": room(HALL, hallway, box),
  "kitchen-clear": room(KITCHEN, kitchen, ""),
};

(async () => {
  const browser = await chromium.launch();
  const page = await browser.newPage({ viewport: { width: W, height: H } });
  for (const [name, scene] of Object.entries(PICTURES)) {
    const grain = `<rect width="${W}" height="${H}" filter="url(#grain)" opacity=".12"/>`;
    await page.setContent(`<body style="margin:0"><svg xmlns="http://www.w3.org/2000/svg" width="${W}" height="${H}" style="display:block">${scene}${grain}${label}</svg>`);
    await page.screenshot({ path: path.join(OUT, `${name}.jpg`), type: "jpeg", quality: 80 });
  }
  await browser.close();
})();
