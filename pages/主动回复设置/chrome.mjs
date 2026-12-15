const MORE_ACTIONS_MEDIA = "(max-width: 560px)";
const COMPACT_NAV_MEDIA = "(max-width: 1024px)";
const DIM_KEY = "selfreply-dim";
const BOLD_KEY = "selfreply-bold";
const REDUCED_MOTION_MEDIA = "(prefers-reduced-motion: reduce)";
// MediaQueryList 是活对象：`.matches` 会随环境变化，故惰性持有一份单例复用，
// 不必每次调用都新建一个。
let reducedMotionQuery = null;
function prefersReducedMotion() {
  if (!window.matchMedia) return false;
  if (!reducedMotionQuery) reducedMotionQuery = window.matchMedia(REDUCED_MOTION_MEDIA);
  return reducedMotionQuery.matches;
}
export function setupMoreActionsMenu(els) {
  if (!els.moreActions || !els.moreActionsBtn || !els.moreActionsMenu) return;
  const media = window.matchMedia(MORE_ACTIONS_MEDIA);
  const setOpen = (open, focusMenu = false) => {
    const compact = media.matches;
    const visible = compact && Boolean(open);
    els.moreActionsMenu.hidden = compact ? !visible : false;
    // 桌面菜单常显、trigger 隐藏，不渲染折叠态。
    if (compact) els.moreActionsBtn.setAttribute("aria-expanded", String(visible));
    else els.moreActionsBtn.removeAttribute("aria-expanded");
    if (visible && focusMenu) {
      const first = els.moreActionsMenu.querySelector("button:not([disabled])");
      window.requestAnimationFrame(() => first?.focus());
    }
  };
  // 关闭时若焦点还在菜单里（点了菜单项 / 键盘操作后），隐藏菜单会让焦点掉到
  // body，键盘用户的下一次 Tab 从文档开头重新开始。焦点不在菜单内时不还
  // （点页面别处关闭、断点切换），免得把用户正处的焦点抢到触发器上。
  // 桌面端菜单常显、trigger 是 display:none，focus() 对它本就是 no-op。
  const closeMenu = () => {
    const restoreFocus = Boolean(
      document.activeElement &&
        els.moreActionsMenu.contains(document.activeElement),
    );
    setOpen(false);
    if (restoreFocus) els.moreActionsBtn.focus();
  };
  els.moreActionsBtn.addEventListener("click", () => {
    setOpen(els.moreActionsMenu.hidden, true);
  });
  els.moreActionsMenu.querySelectorAll("button").forEach((button) => {
    button.addEventListener("click", closeMenu);
  });
  document.addEventListener("click", (event) => {
    if (media.matches && !els.moreActions.contains(event.target)) closeMenu();
  });
  document.addEventListener("keydown", (event) => {
    if (event.key !== "Escape" || !media.matches || els.moreActionsMenu.hidden) return;
    event.preventDefault();
    closeMenu();
    els.moreActionsBtn.focus();
  });
  media.addEventListener("change", closeMenu);
  closeMenu();
}
export function updateNavFades(els) {
  if (!els.sidenavList) return;
  const list = els.sidenavList;
  // 渐隐元素在 setup 阶段随 els 一次性解析（scroll/resize 每次都要读它们，
  // 现查会把两次 DOM 查询塞进滚动热路径）。元素同一且无动态增删，存引用安全。
  if (els.sidenavFadeStart)
    els.sidenavFadeStart.classList.toggle("is-hidden", list.scrollLeft <= 4);
  if (els.sidenavFadeEnd) {
    const atEnd = list.scrollLeft + list.clientWidth >= list.scrollWidth - 4;
    els.sidenavFadeEnd.classList.toggle("is-hidden", atEnd);
  }
}
function syncMobileTabs(els, active) {
  if (!els.mobileTabbar || !active) return;
  const group = active.dataset.group;
  els.mobileTabbar.querySelectorAll(".mtab").forEach((tab) => {
    const current = tab.dataset.target === group;
    tab.classList.toggle("is-current", current);
    if (current) tab.setAttribute("aria-current", "location");
    else tab.removeAttribute("aria-current");
  });
}
function setCurrentNav(els, active) {
  document.querySelectorAll(".sidenav-link").forEach((link) => {
    const on = link === active;
    link.classList.toggle("is-current", on);
    if (on) link.setAttribute("aria-current", "location");
    else link.removeAttribute("aria-current");
  });
  updateNavFades(els);
  if (active && els.sidenavList && window.matchMedia("(max-width: 1024px)").matches) {
    const linkRect = active.getBoundingClientRect();
    const listRect = els.sidenavList.getBoundingClientRect();
    if (linkRect.left < listRect.left + 2 || linkRect.right > listRect.right - 2) {
      const delta = linkRect.left - listRect.left - (listRect.width - linkRect.width) / 2;
      els.sidenavList.scrollTo({
        left: els.sidenavList.scrollLeft + delta,
        behavior: prefersReducedMotion() ? "auto" : "smooth",
      });
    }
  }
  syncMobileTabs(els, active);
}
// 章节跳转单点：侧栏链接与移动 tab 共用（差别只在 preventDefault /
// history 与「谁负责 setCurrentNav」，由调用方各自处理）。
function jumpToSection(targetId) {
  const target = document.getElementById(targetId);
  if (!target) return false;
  const details = target.closest("details");
  if (details && !details.open) details.open = true;
  target.scrollIntoView({
    behavior: prefersReducedMotion() ? "auto" : "smooth",
    block: "start",
  });
  return true;
}
// 导航点击后到用户真正开始滚动前，高亮锁在被点的分区：长距离平滑滚动会
// 经过其他章节，靠近页底时目标也可能无法顶到阅读线，几何计算会改错。
let navClickOverride = null;
function releaseNavClickOverride() {
  navClickOverride = null;
}
function updateActiveNav(els) {
  if (navClickOverride) return;
  const links = Array.from(document.querySelectorAll(".sidenav-link"));
  if (!links.length) return;
  const pairs = links
    .map((link) => [link, document.getElementById(link.dataset.target)])
    .filter(([, section]) => Boolean(section));
  if (!pairs.length) return;
  const y = window.scrollY || document.documentElement.scrollTop || 0;
  const doc = document.documentElement;
  const viewport = window.innerHeight || doc.clientHeight;
  let active = pairs[0][0];
  if (y <= 2) {
    active = pairs[0][0];
  } else if (y + viewport >= doc.scrollHeight - 2) {
    active = pairs[pairs.length - 1][0];
  } else {
    const topbarBottom = els.topbar ? els.topbar.getBoundingClientRect().bottom : 0;
    let blockerBottom = topbarBottom;
    const nav = els.sidenavList?.closest(".sidenav");
    if (nav && window.matchMedia(COMPACT_NAV_MEDIA).matches) {
      blockerBottom = Math.max(blockerBottom, nav.getBoundingClientRect().bottom);
    }
    const readingLine = blockerBottom + 16;
    for (const [link, section] of pairs) {
      if (section.getBoundingClientRect().top <= readingLine) active = link;
      else break;
    }
  }
  if (!active.classList.contains("is-current")) setCurrentNav(els, active);
}
export function setupNav(els) {
  const links = Array.from(document.querySelectorAll(".sidenav-link"));
  if (!links.length) return;
  const byTarget = new Map(links.map((link) => [link.dataset.target, link]));
  links.forEach((link) => {
    link.addEventListener("click", (e) => {
      if (!jumpToSection(link.dataset.target)) return;
      e.preventDefault();
      try {
        history.replaceState(null, "", "#" + link.dataset.target);
      } catch (_) {
        /* ignore */
      }
      navClickOverride = link.dataset.target;
      setCurrentNav(els, link);
    });
  });
  // 用户开始滚动或操作页面时解除点击锁定，交回几何高亮。
  window.addEventListener("wheel", releaseNavClickOverride, { passive: true });
  window.addEventListener("touchstart", releaseNavClickOverride, { passive: true });
  window.addEventListener(
    "pointerdown",
    (event) => {
      if (
        event.target instanceof Element &&
        !event.target.closest(".sidenav, .mobile-tabbar")
      )
        releaseNavClickOverride();
    },
    { passive: true },
  );
  window.addEventListener(
    "keydown",
    (event) => {
      if (["ArrowDown", "ArrowUp", "PageDown", "PageUp", "Home", "End", " "].includes(event.key))
        releaseNavClickOverride();
    },
    true,
  );
  document.querySelectorAll("details").forEach((details) => {
    details.addEventListener("toggle", () => {
      if (!navClickOverride) updateActiveNav(els);
    });
  });
  let initialId = "";
  try {
    initialId = decodeURIComponent((window.location.hash || "").slice(1));
  } catch {
    // 截断或手工损坏的 #hash 不应阻塞页面初始化，按无锚点处理。
  }
  const initialLink = byTarget.get(initialId);
  if (initialLink) {
    navClickOverride = initialId;
    setCurrentNav(els, initialLink);
  } else {
    setCurrentNav(els, links[0]);
    updateActiveNav(els);
  }
}
export function setupMobileTabs(els) {
  if (!els.mobileTabbar) return;
  const byTarget = new Map(
    Array.from(document.querySelectorAll(".sidenav-link")).map((link) => [
      link.dataset.target,
      link,
    ]),
  );
  els.mobileTabbar.querySelectorAll(".mtab").forEach((tab) => {
    tab.addEventListener("click", () => {
      if (!jumpToSection(tab.dataset.target)) return;
      const link = byTarget.get(tab.dataset.target);
      if (!link) return;
      navClickOverride = tab.dataset.target;
      setCurrentNav(els, link);
    });
  });
}
export function updateTopbarStuck(els) {
  if (!els.topbar) return;
  const y = window.scrollY || document.documentElement.scrollTop || 0;
  els.topbar.classList.toggle("is-stuck", y > 8);
}
/* 高度变量仅用于侧栏和锚点偏移，按整数变化更新，避免反向影响顶栏布局。 */
export function syncTopbarHeight(els) {
  if (!els.topbar || typeof window.ResizeObserver !== "function") return;
  const write = () => {
    const height = Math.round(els.topbar.getBoundingClientRect().height);
    if (!height) return;
    const root = document.documentElement;
    if (root.style.getPropertyValue("--topbar-h") === `${height}px`) return;
    root.style.setProperty("--topbar-h", `${height}px`);
  };
  // 不存引用也不 disconnect 是刻意的：observer 随页面生命周期存续，本页没有
  // 会重建 topbar 的局部重渲染，拆卸由整页卸载负责。
  new window.ResizeObserver(write).observe(els.topbar);
  write();
}
/* 横排吸顶导航的真实高度写入 --sidenav-h，锚点 scroll-margin 与阅读线共用。 */
export function syncStickyNavOffset(els) {
  const nav = els.sidenavList?.closest(".sidenav");
  if (!nav) return;
  const write = () => {
    const compact = window.matchMedia(COMPACT_NAV_MEDIA).matches;
    const height = compact ? Math.round(nav.getBoundingClientRect().height) : 0;
    const root = document.documentElement;
    if (root.style.getPropertyValue("--sidenav-h") === `${height}px`) return;
    root.style.setProperty("--sidenav-h", `${height}px`);
  };
  if (typeof window.ResizeObserver === "function")
    new window.ResizeObserver(write).observe(nav);
  window.matchMedia(COMPACT_NAV_MEDIA).addEventListener("change", write);
  write();
}
export function createScrollHandler(els) {
  let ticking = false;
  return () => {
    if (ticking) return;
    ticking = true;
    requestAnimationFrame(() => {
      updateTopbarStuck(els);
      updateActiveNav(els);
      ticking = false;
    });
  };
}
/* 压暗/粗体开关的引用一次解析后缓存：applyDim/applyBold 会被 restoreDimBold、
   restoreTheme 与点击回调各自调到，每次都 getElementById 是重复查询（元素
   同一且无动态增删）。与 reducedMotionQuery 同款惰性缓存，不引入新的 init 阶段。
   查不到时不进缓存：那意味着页面还没渲染出这两个按钮，后续调用仍要重查。 */
const dimBoldButtons = {};
function dimBoldButton(id) {
  if (!dimBoldButtons[id]) dimBoldButtons[id] = document.getElementById(id);
  return dimBoldButtons[id];
}
export function applyDim(on) {
  document.documentElement.classList.toggle("dimmed", on);
  const btn = dimBoldButton("dimBtn");
  if (btn) setPressed(btn, on);
  try {
    localStorage.setItem(DIM_KEY, on ? "1" : "0");
  } catch (e) {
    /* ignore */
  }
}
export function applyBold(on) {
  document.documentElement.classList.toggle("bold-text", on);
  const btn = dimBoldButton("boldBtn");
  if (btn) setPressed(btn, on);
  try {
    localStorage.setItem(BOLD_KEY, on ? "1" : "0");
  } catch (e) {
    /* ignore */
  }
}
// 开关的视觉态与 aria-pressed 同源：只改类会让读屏用户看到一个"没有状态"
// 的按钮（.active 是纯视觉约定）。
function setPressed(button, on) {
  button.classList.toggle("active", on);
  button.setAttribute("aria-pressed", String(Boolean(on)));
}
const touched = { dim: false, bold: false };
function markDimTouched() {
  touched.dim = true;
}
function markBoldTouched() {
  touched.bold = true;
}
export function dimWasTouched() {
  return touched.dim;
}
export function boldWasTouched() {
  return touched.bold;
}
// 两个「动过没有」的判据各自独立：提交侧逐个字段用它自己的判据（见
// theme.mjs persistTheme）。不要退回「任一被动过就两个一起提交」的总判据：
// GET /ui/theme 在途期间点一下 dim，DOM 里的 bold 还是本地默认 false，
// 一并提交就把服务端上没动过的开关静默抹掉了。
/* 主题与压暗/粗体同属"用户即时选择优先于迟到服务端值"：GET ui/theme 在途最长
   FETCH_TIMEOUT_MS，期间点过主题就不得被旧响应覆盖：后到的旧响应只丢弃，不回写。 */
let themeTouched = false;
export function markThemeTouched() {
  themeTouched = true;
}
export function themeWasTouched() {
  return themeTouched;
}
export function restoreDimBold() {
  try {
    if (localStorage.getItem(DIM_KEY) === "1") applyDim(true);
    if (localStorage.getItem(BOLD_KEY) === "1") applyBold(true);
  } catch (e) {
    /* ignore */
  }
}
export function bindDimBoldButtons(onChange) {
  const dimBtn = dimBoldButton("dimBtn");
  const boldBtn = dimBoldButton("boldBtn");
  if (dimBtn) {
    dimBtn.addEventListener("click", () => {
      markDimTouched();
      applyDim(!document.documentElement.classList.contains("dimmed"));
      onChange?.();
    });
  }
  if (boldBtn) {
    boldBtn.addEventListener("click", () => {
      markBoldTouched();
      applyBold(!document.documentElement.classList.contains("bold-text"));
      onChange?.();
    });
  }
}
export function hideBoot(els) {
  if (els.boot) els.boot.classList.add("is-hidden");
}
