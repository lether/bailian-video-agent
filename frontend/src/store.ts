/* 全局状态仓库：一份可变的工作态 + 订阅通知。各域模块只依赖 get/set，互不 import，避免循环依赖。
   组件用 useStore(selector) 订阅自己关心的切片；set 做浅合并并通知，选择器结果没变的组件不重渲染。 */
import { useRef, useSyncExternalStore } from "react";

export type Listener = () => void;

export interface Store<T extends object> {
  get(): T;
  set(patch: Partial<T>): void;
  subscribe(l: Listener): () => void;
}

export function createStore<T extends object>(initial: T): Store<T> {
  let state = initial;
  const listeners = new Set<Listener>();
  return {
    get: () => state,
    set(patch) {
      state = { ...state, ...patch };
      listeners.forEach((l) => l());
    },
    subscribe(l) {
      listeners.add(l);
      return () => {
        listeners.delete(l);
      };
    },
  };
}

/* 浅比较：对象/数组逐项比，其余按 Object.is */
export function shallowEqual(a: unknown, b: unknown): boolean {
  if (Object.is(a, b)) return true;
  if (!a || !b || typeof a !== "object" || typeof b !== "object") return false;
  const x = a as Record<string, unknown>, y = b as Record<string, unknown>;
  const kx = Object.keys(x), ky = Object.keys(y);
  if (kx.length !== ky.length) return false;
  for (const k of kx) if (!Object.is(x[k], y[k])) return false;
  return true;
}

/* 订阅状态切片：选择器每次返回的新对象/数组若与上次内容相同，沿用旧引用，组件不重渲染 */
export function useStore<T extends object, R>(store: Store<T>, selector: (s: T) => R): R {
  const cache = useRef<R | null>(null);
  const getSnapshot = (): R => {
    const next = selector(store.get());
    if (cache.current === null || !shallowEqual(cache.current, next)) cache.current = next;
    return cache.current;
  };
  return useSyncExternalStore(store.subscribe, getSnapshot, getSnapshot);
}
