import { readFile } from "node:fs/promises";
import { gzipSync } from "node:zlib";
import path from "node:path";
import process from "node:process";

const root = path.resolve("dist");
const indexHtml = await readFile(path.join(root, "index.html"), "utf8").catch(() => {
  console.error("dist/index.html 不存在，请先运行 npm run build");
  process.exit(1);
});

const entryAssets = [...new Set(
  [...indexHtml.matchAll(/(?:src|href)="([^"]+\.(?:js|css))"/g)].map((match) => match[1])
)].filter((asset) => asset.startsWith("/assets/"));

if (entryAssets.length === 0) {
  console.error("没有在 index.html 找到首屏 assets");
  process.exit(1);
}

let initialJsGzip = 0;
const report = [];
for (const asset of entryAssets) {
  const file = path.join(root, asset.replace(/^\//, ""));
  const buffer = await readFile(file).catch(() => null);
  if (!buffer) continue;
  const gzip = gzipSync(buffer).length;
  if (asset.endsWith(".js")) initialJsGzip += gzip;
  report.push({ asset, raw: buffer.length, gzip });
}

for (const item of report) {
  console.log(
    `${item.asset} raw=${(item.raw / 1024).toFixed(1)}KB gzip=${(item.gzip / 1024).toFixed(1)}KB`
  );
}

const budget = 200 * 1024;
console.log(`initial JS gzip=${(initialJsGzip / 1024).toFixed(1)}KB budget=${budget / 1024}KB`);
if (initialJsGzip > budget) {
  console.error("首屏 JS 超过 200KB gzip 预算");
  process.exit(1);
}
