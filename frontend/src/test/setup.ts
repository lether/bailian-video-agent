import "@testing-library/jest-dom/vitest";

/* jsdom 没有实现媒体播放与滚动定位：给出最小桩，组件调用时不抛错（真实行为在浏览器里验证） */
if (typeof HTMLMediaElement !== "undefined") {
  HTMLMediaElement.prototype.play = () => Promise.resolve();
  HTMLMediaElement.prototype.pause = () => {};
}
if (typeof Element !== "undefined" && !Element.prototype.scrollIntoView) {
  Element.prototype.scrollIntoView = () => {};
}
/* jsdom 没有 PointerEvent：补一个继承 MouseEvent 的最小实现，fireEvent.pointer* 才带得上指针坐标（拖动类交互测试用） */
if (typeof window !== "undefined" && typeof window.PointerEvent !== "function") {
  class PointerEventShim extends MouseEvent {
    pointerId = 1;
    pointerType = "mouse";
    isPrimary = true;
  }
  Object.defineProperty(window, "PointerEvent", { value: PointerEventShim, configurable: true, writable: true });
}
