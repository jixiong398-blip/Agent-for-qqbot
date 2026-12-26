// SPDX-License-Identifier: MIT
let NativeToolRegistry;
try { ({ NativeToolRegistry } = await import('@deepseek-ai/dsh-tools/pipeline')); }
catch (error) { if (error.code !== 'ERR_PACKAGE_PATH_NOT_EXPORTED') throw error; }

/** Use the same per-Agent allowlist for step declarations and dispatch. */
export function selectNativeToolView(ctx, agent, allowed) {
  if (!NativeToolRegistry) {
    ctx.tools.presentAs('native');
    if (allowed) ctx.on('system-prompt/assemble', async (_assembly, { agent: current }, next) => {
      const assembly = await next();
      if (current !== agent || !Array.isArray(assembly.tools)) return assembly;
      const names = allowed();
      return { ...assembly, tools: assembly.tools.filter(tool => names.has(tool.name)) };
    });
    return;
  }
  if (!allowed) {
    ctx.tools.setRoot(new NativeToolRegistry());
    return;
  }
  ctx.tools.setRoot(new class extends NativeToolRegistry {
    get(name, scope) {
      if (scope !== undefined && (scope !== agent || !allowed().has(name))) return undefined;
      return super.get(name, scope);
    }
    getAll(scope) {
      if (scope === undefined) return super.getAll(scope);
      if (scope !== agent) return [];
      const names = allowed();
      return super.getAll(scope).filter(tool => names.has(tool.name));
    }
  }());
}
