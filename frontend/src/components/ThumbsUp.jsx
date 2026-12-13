import React, { useEffect, useLayoutEffect, useRef, useState } from "react";

/**
 * The avatar rises out of a bar with its fists on its hips, swings one arm up,
 * gives a thumbs-up with a wink, and sinks back.
 *
 * The movement is hand-made animation: 16 drawn frames, played as a strip
 * (public/thumbs-up/frames.webp, built from data/thumbs-up-source.gif by
 * scripts/build_thumbs_up_frames.py). This component only loads the strip,
 * picks where it stands and starts it; the rise, the frame stepping and the
 * exit are CSS keyframes (styles.css, "Thumbs-up"), so there is no animation
 * library involved.
 *
 * Where it stands is measured, not assumed from a breakpoint:
 *
 *   - "side": its default box, on the footer bar in the bottom-right corner,
 *     clears the chat window. It stands there, beside the chat, and holds its
 *     pose for the full 4.9 s.
 *   - "composer": that box would overlap the chat — every phone, and most
 *     laptops, where the gap beside a 896 px chat is narrower than the figure.
 *     It used to stand there anyway, on top of the send button. Now it comes
 *     out of the top edge of the composer instead, at the chat's right edge,
 *     so the input and the send button below that edge stay clear, and it uses
 *     the 3.4 s version with the shorter hold.
 *
 * Nothing moves until the strip has loaded and the placement is known, so a
 * slow connection delays the entrance instead of showing an empty box rising.
 * It plays once per mount; the parent re-keys it to play again and unmounts it
 * on `onDone`.
 */
export default function ThumbsUp({ onDone }) {
  const stageRef = useRef(null);
  const [ready, setReady] = useState(false);
  const [placement, setPlacement] = useState(null);

  useLayoutEffect(() => {
    const stage = stageRef.current;
    const chat = document.querySelector("[data-chat-window]");
    const composer = chat?.querySelector("[data-chat-composer]");
    if (!stage || !chat || !composer) {
      setPlacement({ mode: "side" });
      return;
    }
    const box = stage.getBoundingClientRect();
    const chatBox = chat.getBoundingClientRect();
    if (box.left >= chatBox.right) {
      setPlacement({ mode: "side" });
      return;
    }
    const bar = composer.getBoundingClientRect();
    setPlacement({
      mode: "composer",
      style: {
        bottom: `${window.innerHeight - bar.top}px`,
        right: `${Math.max(0, window.innerWidth - chatBox.right)}px`,
      },
    });
  }, []);

  // The placement is measured once. If the window changes size while it plays
  // — a resize, or a phone keyboard opening as the visitor starts typing — it
  // could end up over the send button again, so it leaves instead. Re-placing
  // it mid-animation would restart the animation, which looks worse.
  const doneRef = useRef(onDone);
  doneRef.current = onDone;
  useEffect(() => {
    const leave = () => doneRef.current?.();
    window.addEventListener("resize", leave);
    return () => window.removeEventListener("resize", leave);
  }, []);

  const playing = ready && placement !== null;

  return (
    <div
      ref={stageRef}
      className={`thumbs-up${placement ? ` thumbs-up--${placement.mode}` : ""}${playing ? " is-playing" : ""}`}
      style={placement?.style}
      aria-hidden="true"
    >
      <div
        className="thumbs-figure"
        onAnimationEnd={(event) => {
          // thumbs-rise beside the chat, thumbs-rise-short on the composer.
          if (event.animationName.startsWith("thumbs-rise")) onDone?.();
        }}
      >
        <div className="thumbs-window">
          <img
            className="thumbs-strip"
            src="/thumbs-up/frames.webp"
            alt=""
            draggable="false"
            onLoad={() => setReady(true)}
            // No figure is better than a broken one.
            onError={() => onDone?.()}
          />
        </div>
      </div>
    </div>
  );
}
