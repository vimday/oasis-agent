// Link only. Evaluating the entrypoint starts polling and requires browser APIs.
import { readFileSync } from "node:fs";
import { SourceTextModule } from "node:vm";

const {entries, sources} = JSON.parse(readFileSync(0, "utf8"));
const modules = new Map();
for (const [name, source] of Object.entries(sources)) {
  modules.set(name, new SourceTextModule(source, {identifier: name}));
}
function resolve(specifier, parent) {
  const dependency = specifier.startsWith("./") && modules.get(specifier.slice(2));
  if (!dependency) {
    throw new Error(`${parent.identifier}: missing or external console module: ${specifier}`);
  }
  return dependency;
}
for (const entry of entries) {
  const root = modules.get(entry);
  if (root.status === "unlinked") await root.link(resolve);
}
const unused = [...modules.keys()].filter(name => modules.get(name).status !== "linked");
if (unused.length) throw new Error("unreachable console modules: " + unused.join(", "));
