// The desktop app opens frontend/dist/index.html from file://. An absolute
// asset URL ("/assets/...") then resolves to the root of the disk and the
// window stays blank, so fail the build if one appears (REA-R1-01).
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

const root = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const dist = path.resolve(process.argv[2] || path.join(root, "frontend", "dist"));
const html = fs.readFileSync(path.join(dist, "index.html"), "utf8");
const urls = [...html.matchAll(/(?:src|href)="([^"]+)"/g)].map((match) => match[1]);
const wrong = urls.filter((url) => !url.startsWith("./") || !fs.existsSync(path.join(dist, url)));
if (!urls.length || wrong.length) {
  console.error(`Built asset URLs must be relative and must exist. Wrong: ${wrong.join(", ") || "(no assets found)"}`);
  process.exit(1);
}
console.log(`OK: ${urls.length} relative asset URL(s) in ${path.relative(process.cwd(), dist) || dist}`);
