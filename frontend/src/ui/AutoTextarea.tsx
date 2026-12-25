import { memo, useLayoutEffect, useRef, type TextareaHTMLAttributes } from "react";

type Props = TextareaHTMLAttributes<HTMLTextAreaElement> & {
  value: string;
  fitKey?: unknown; // 变化时重新定高（如所属视图切回前台：隐藏期间量不到内容高度）
};

/* 高度随内容撑开的文本域：内容变化后按 scrollHeight 定高（量不到高度时不写，避免隐藏期间被定成 0） */
export const AutoTextarea = memo(function AutoTextarea({ fitKey, ...rest }: Props) {
  const ref = useRef<HTMLTextAreaElement | null>(null);
  useLayoutEffect(() => {
    const el = ref.current;
    if (!el) return;
    el.style.height = "auto";
    if (el.scrollHeight) el.style.height = el.scrollHeight + "px";
  }, [rest.value, fitKey]);
  return <textarea ref={ref} {...rest} />;
});
