/**
 * ZipVault 页面包：压缩 / 解压 / 找回密码。
 *
 * 契约：零 npm 依赖、不 import 宿主任何代码；一切能力经 ctx 注入
 * （调用引擎 / 文件选择 / 配置读写 / 进度事件），因此同一份代码可在
 * hub、solo、（未来）web 任意宿主下挂载。
 */

export interface ToolContext {
  /** 调用引擎 op */
  invoke(op: string, args: Record<string, unknown>): Promise<unknown>;
  /** 订阅进度事件，返回退订函数 */
  onProgress(cb: (e: { label: string; done: number; total: number }) => void): () => void;
  /** 宿主文件选择（mac/win 桌面为系统对话框） */
  pick(kind: 'file' | 'files' | 'folder'): Promise<string[] | null>;
  /** 读取 hub 配置中心里本工具的配置（schema 见 manifest） */
  getConfig(): Promise<Record<string, unknown>>;
}

export const title = 'ZipVault';

const CHARSETS: Array<[string, string, string]> = [
  ['digits', '0-9', '0123456789'],
  ['lower', 'a-z', 'abcdefghijklmnopqrstuvwxyz'],
  ['upper', 'A-Z', 'ABCDEFGHIJKLMNOPQRSTUVWXYZ'],
  ['symbols', '符号', '!"#$%&\'()*+,-./:;<=>?@[\\]^_`{|}~'],
  ['space', '空格', ' '],
];

function el<K extends keyof HTMLElementTagNameMap>(
  tag: K,
  attrs: Partial<Record<'class' | 'type' | 'placeholder' | 'value' | 'title', string>> = {},
  text?: string,
): HTMLElementTagNameMap[K] {
  const node = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs)) {
    if (v !== undefined) (node as unknown as Record<string, string>)[k] = v;
  }
  if (text !== undefined) node.textContent = text;
  return node;
}

/** 挂载页面；返回清理函数 */
export function mount(root: HTMLElement, ctx: ToolContext): () => void {
  root.replaceChildren();
  const unsubs: Array<() => void> = [];

  const style = el('style');
  style.textContent = `
    .zv-page { font: 14px/1.6 system-ui, sans-serif; color: #1d1d1f; padding: 16px 20px; }
    .zv-card { border: 1px solid #e5e5ea; border-radius: 10px; padding: 14px 16px; margin-bottom: 14px; background: #fff; }
    .zv-card h3 { margin: 0 0 10px; font-size: 15px; }
    .zv-row { display: flex; gap: 8px; align-items: center; margin: 6px 0; flex-wrap: wrap; }
    .zv-row label { min-width: 5em; color: #555; }
    .zv-input { flex: 1; min-width: 220px; padding: 6px 9px; border: 1px solid #d1d1d6; border-radius: 6px; font-size: 13px; }
    .zv-btn { padding: 6px 14px; border: none; border-radius: 6px; background: #0a84ff; color: #fff; cursor: pointer; font-size: 13px; }
    .zv-btn:disabled { background: #aqua; opacity: .5; cursor: default; }
    .zv-btn.ghost { background: #e5e5ea; color: #1d1d1f; }
    .zv-bar { height: 6px; border-radius: 3px; background: #e5e5ea; overflow: hidden; margin: 8px 0 4px; }
    .zv-bar > div { height: 100%; width: 0; background: #0a84ff; transition: width .12s; }
    .zv-log { font: 12px/1.5 ui-monospace, monospace; color: #555; white-space: pre-wrap; max-height: 180px; overflow: auto; background: #f7f7f9; border-radius: 6px; padding: 8px 10px; margin-top: 8px; }
    .zv-chip { display: inline-flex; align-items: center; gap: 4px; font-size: 13px; }
  `;
  root.append(style);

  const page = el('div', { class: 'zv-page' });
  root.append(page);

  // ---------- 状态条（进度 + 日志） ----------
  const bar = el('div', { class: 'zv-bar' });
  const fill = el('div');
  bar.append(fill);
  const status = el('div', { class: '' }, '就绪');
  status.style.cssText = 'font-size:12px;color:#888;';
  const log = el('div', { class: 'zv-log' }, '');

  unsubs.push(
    ctx.onProgress((e) => {
      const pct = e.total > 0 ? Math.min(100, (e.done / e.total) * 100) : 0;
      fill.style.width = `${pct.toFixed(1)}%`;
      status.textContent = `${e.label} · ${fmtBytes(e.done)} / ${fmtBytes(e.total)}（${pct.toFixed(1)}%）`;
    }),
  );

  let running = false;
  async function run(button: HTMLButtonElement, fn: () => Promise<void>): Promise<void> {
    if (running) return;
    running = true;
    button.disabled = true;
    fill.style.width = '0%';
    log.textContent = '';
    try {
      await fn();
      status.textContent = '完成 ✔';
      fill.style.width = '100%';
    } catch (err) {
      const e = err as { code?: string; message?: string };
      if (e?.code === 'cancelled') {
        status.textContent = '已取消';
      } else {
        status.textContent = `失败：${e?.message ?? String(err)}`;
        log.textContent += `${e?.message ?? String(err)}\n`;
      }
    } finally {
      running = false;
      button.disabled = false;
    }
  }

  // ---------- 压缩 ----------
  const cCard = el('div', { class: 'zv-card' });
  cCard.append(el('h3', {}, '压缩'));
  const cPaths = el('input', { class: 'zv-input', placeholder: '选择文件夹或文件（可多选）' }) as HTMLInputElement;
  const cBrowseF = el('button', { class: 'zv-btn ghost', title: '选择文件' }, '选文件…');
  const cBrowseD = el('button', { class: 'zv-btn ghost', title: '选择文件夹' }, '选文件夹…');
  const cFormat = el('select', { class: 'zv-input' }) as HTMLSelectElement;
  cFormat.style.flex = '0 0 90px';
  cFormat.append(new Option('zip', 'zip'), new Option('7z', '7z'));
  const cBits = el('select', { class: 'zv-input' }) as HTMLSelectElement;
  cBits.style.flex = '0 0 120px';
  cBits.append(new Option('AES-256', '256'), new Option('AES-192', '192'), new Option('AES-128', '128'));
  const cPwd = el('input', { class: 'zv-input', type: 'password', placeholder: '密码（留空不加密）' }) as HTMLInputElement;
  const cGo = el('button', { class: 'zv-btn' }, '开始压缩');
  const cRow1 = el('div', { class: 'zv-row' });
  cRow1.append(cPaths, cBrowseF, cBrowseD);
  const cRow2 = el('div', { class: 'zv-row' });
  {
    const l1 = el('label', {}, '格式'); l1.style.minWidth = '0';
    const l2 = el('label', {}, '强度'); l2.style.minWidth = '0';
    cRow2.append(l1, cFormat, l2, cBits, cPwd, cGo);
  }
  cCard.append(cRow1, cRow2);
  page.append(cCard);

  cBrowseF.onclick = async () => {
    const picked = await ctx.pick('files');
    if (picked) cPaths.value = picked.join('\n');
  };
  cBrowseD.onclick = async () => {
    const picked = await ctx.pick('folder');
    if (picked) cPaths.value = picked.join('\n');
  };
  cGo.onclick = () =>
    run(cGo, async () => {
      const targets = cPaths.value.split('\n').map((s) => s.trim()).filter(Boolean);
      if (!targets.length) throw new Error('请先选择要压缩的内容');
      const cfg = await ctx.getConfig();
      const r = (await ctx.invoke('compress', {
        targets,
        fmt: cFormat.value,
        password: cPwd.value || undefined,
        aes_bits: Number(cBits.value),
        split_mode: cfg['split_never'] ? 'never' : 'auto',
        volume_mb: Number(cfg['volume_mb'] ?? 40),
      })) as { volumes: string[]; original_bytes: number; compressed_bytes: number; elapsed: number };
      log.textContent = `已生成 ${r.volumes.length} 个卷：\n${r.volumes.join('\n')}\n`
        + `${fmtBytes(r.original_bytes)} → ${fmtBytes(r.compressed_bytes)}，用时 ${r.elapsed.toFixed(1)}s`;
    });

  // ---------- 解压 ----------
  const eCard = el('div', { class: 'zv-card' });
  eCard.append(el('h3', {}, '解压'));
  const ePath = el('input', { class: 'zv-input', placeholder: '选择压缩包（分卷选第一卷 .001）' }) as HTMLInputElement;
  const eBrowse = el('button', { class: 'zv-btn ghost' }, '浏览…');
  const ePwd = el('input', { class: 'zv-input', type: 'password', placeholder: '密码（加密包必填）' }) as HTMLInputElement;
  const eGo = el('button', { class: 'zv-btn' }, '解压');
  const eInfo = el('button', { class: 'zv-btn ghost' }, '查看信息');
  const eRow1 = el('div', { class: 'zv-row' });
  eRow1.append(ePath, eBrowse, eInfo);
  const eRow2 = el('div', { class: 'zv-row' });
  eRow2.append(ePwd, eGo);
  eCard.append(eRow1, eRow2);
  page.append(eCard);

  eBrowse.onclick = async () => {
    const picked = await ctx.pick('file');
    if (picked) ePath.value = picked[0] ?? '';
  };
  eInfo.onclick = () =>
    run(eInfo, async () => {
      const info = await ctx.invoke('inspect', { path: ePath.value.trim() });
      log.textContent = JSON.stringify(info, null, 2);
    });
  eGo.onclick = () =>
    run(eGo, async () => {
      if (!ePath.value.trim()) throw new Error('请先选择压缩包');
      const r = (await ctx.invoke('extract', {
        path: ePath.value.trim(),
        password: ePwd.value || undefined,
      })) as { tops: string[] };
      log.textContent = `已解出到同级目录：\n${r.tops.join('\n')}`;
    });

  // ---------- 找回密码 ----------
  const kCard = el('div', { class: 'zv-card' });
  kCard.append(el('h3', {}, '找回密码（仅限自己的加密包）'));
  const kPath = el('input', { class: 'zv-input', placeholder: '选择加密的压缩包' }) as HTMLInputElement;
  const kBrowse = el('button', { class: 'zv-btn ghost' }, '浏览…');
  const kMin = el('input', { class: 'zv-input', type: 'number', value: '1', title: '最短位数' }) as HTMLInputElement;
  kMin.style.flex = '0 0 70px';
  const kMax = el('input', { class: 'zv-input', type: 'number', value: '4', title: '最长位数' }) as HTMLInputElement;
  kMax.style.flex = '0 0 70px';
  const kGo = el('button', { class: 'zv-btn' }, '开始枚举');
  const kRow1 = el('div', { class: 'zv-row' });
  kRow1.append(kPath, kBrowse);
  const kRow2 = el('div', { class: 'zv-row' });
  {
    const l1 = el('label', {}, '位数'); l1.style.minWidth = '0';
    const dash = el('span', {}, '–');
    kRow2.append(l1, kMin, dash, kMax, kGo);
  }
  const kRow3 = el('div', { class: 'zv-row' });
  const boxes: Array<[HTMLInputElement, string]> = CHARSETS.map(([id, label, chars]) => {
    const box = el('input', { type: 'checkbox' }) as HTMLInputElement;
    box.checked = id === 'lower' || id === 'digits';
    const chip = el('label', { class: 'zv-chip' });
    chip.append(box, el('span', {}, label));
    kRow3.append(chip);
    return [box, chars];
  });
  kCard.append(kRow1, kRow2, kRow3);
  page.append(kCard);

  kBrowse.onclick = async () => {
    const picked = await ctx.pick('file');
    if (picked) kPath.value = picked[0] ?? '';
  };
  kGo.onclick = () =>
    run(kGo, async () => {
      if (!kPath.value.trim()) throw new Error('请先选择加密包');
      const charset = boxes.filter(([box]) => box.checked).map(([, chars]) => chars).join('');
      if (!charset) throw new Error('请至少勾选一种字符集');
      const r = (await ctx.invoke('crack', {
        path: kPath.value.trim(),
        charset,
        min_len: Number(kMin.value) || 1,
        max_len: Number(kMax.value) || 4,
      })) as { password: string | null; tried: number; total: number; elapsed: number };
      log.textContent = r.password
        ? `✔ 找到密码：${r.password}\n尝试 ${r.tried}/${r.total}，用时 ${r.elapsed.toFixed(1)}s`
        : `未找到：枚举完 ${r.tried} 个候选（区间内无命中），用时 ${r.elapsed.toFixed(1)}s`;
    });

  page.append(bar, status, log);

  // 应用默认配置
  ctx.getConfig().then((cfg) => {
    if (cfg['default_format'] === '7z') cFormat.value = '7z';
    if (cfg['aes_bits']) cBits.value = String(cfg['aes_bits']);
  }).catch(() => {});

  return () => {
    for (const u of unsubs) u();
    root.replaceChildren();
  };
}

function fmtBytes(n: number): string {
  let num = n;
  for (const unit of ['B', 'KB', 'MB', 'GB', 'TB']) {
    if (num < 1024 || unit === 'TB') return unit === 'B' ? `${num.toFixed(0)} ${unit}` : `${num.toFixed(1)} ${unit}`;
    num /= 1024;
  }
  return `${n} B`;
}
