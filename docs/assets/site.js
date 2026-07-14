document.documentElement.classList.add("js");

const reduceMotion = matchMedia("(prefers-reduced-motion: reduce)").matches;
const finePointer = matchMedia("(pointer: fine)").matches;
const $ = (selector, root = document) => root.querySelector(selector);
const $$ = (selector, root = document) => [...root.querySelectorAll(selector)];

window.addEventListener("pageshow", () => document.body.classList.remove("is-leaving"));

const menuToggle = $(".menu-toggle");
const navLinks = $(".nav-links");
menuToggle?.addEventListener("click", () => {
  const open = navLinks.classList.toggle("open");
  menuToggle.setAttribute("aria-expanded", String(open));
});

$$('a[href]').forEach((link) => {
  link.addEventListener("click", (event) => {
    const url = new URL(link.href, location.href);
    const samePageHash = url.pathname === location.pathname && url.hash;
    if (event.defaultPrevented || link.target || url.origin !== location.origin || samePageHash) return;
    event.preventDefault();
    document.body.classList.add("is-leaving");
    setTimeout(() => { location.href = url.href; }, reduceMotion ? 0 : 420);
  });
});

const observer = new IntersectionObserver((entries) => {
  entries.forEach((entry) => {
    if (!entry.isIntersecting) return;
    entry.target.classList.add("visible");
    observer.unobserve(entry.target);
  });
}, { threshold: .12 });
$$('.reveal').forEach((element) => observer.observe(element));

if (finePointer && !reduceMotion) {
  const dot = $(".cursor-dot");
  const ring = $(".cursor-ring");
  let mouseX = innerWidth / 2, mouseY = innerHeight / 2;
  let ringX = mouseX, ringY = mouseY;
  addEventListener("pointermove", (event) => {
    mouseX = event.clientX; mouseY = event.clientY;
    dot.style.transform = `translate(${mouseX}px,${mouseY}px) translate(-50%,-50%)`;
  }, { passive: true });
  const drawCursor = () => {
    ringX += (mouseX - ringX) * .15; ringY += (mouseY - ringY) * .15;
    ring.style.transform = `translate(${ringX}px,${ringY}px) translate(-50%,-50%)`;
    requestAnimationFrame(drawCursor);
  };
  drawCursor();
  $$('a,button,[data-tilt]').forEach((element) => {
    element.addEventListener("mouseenter", () => ring.classList.add("is-hovering"));
    element.addEventListener("mouseleave", () => ring.classList.remove("is-hovering"));
  });

  $$('[data-magnetic]').forEach((element) => {
    element.addEventListener("pointermove", (event) => {
      const rect = element.getBoundingClientRect();
      const x = (event.clientX - rect.left - rect.width / 2) * .18;
      const y = (event.clientY - rect.top - rect.height / 2) * .18;
      element.style.transform = `translate(${x}px,${y}px)`;
    });
    element.addEventListener("pointerleave", () => { element.style.transform = ""; });
  });

  $$('[data-tilt]').forEach((element) => {
    element.addEventListener("pointermove", (event) => {
      const rect = element.getBoundingClientRect();
      const rx = ((event.clientY - rect.top) / rect.height - .5) * -7;
      const ry = ((event.clientX - rect.left) / rect.width - .5) * 8;
      element.style.transform = `perspective(900px) rotateX(${rx}deg) rotateY(${ry}deg) translateY(-3px)`;
    });
    element.addEventListener("pointerleave", () => { element.style.transform = ""; });
  });
}

const canvas = $("#signal-field");
if (canvas) {
  const context = canvas.getContext("2d");
  let points = [], width = 0, height = 0, pointer = { x: -1000, y: -1000 };
  const resize = () => {
    const ratio = Math.min(devicePixelRatio || 1, 2);
    width = innerWidth; height = innerHeight;
    canvas.width = width * ratio; canvas.height = height * ratio;
    canvas.style.width = `${width}px`; canvas.style.height = `${height}px`;
    context.setTransform(ratio, 0, 0, ratio, 0, 0);
    const count = Math.min(78, Math.max(30, Math.floor(width / 18)));
    points = Array.from({ length: count }, () => ({
      x: Math.random() * width, y: Math.random() * height,
      vx: (Math.random() - .5) * .18, vy: (Math.random() - .5) * .18,
      r: Math.random() * 1.4 + .4
    }));
  };
  addEventListener("resize", resize);
  addEventListener("pointermove", (event) => { pointer = { x: event.clientX, y: event.clientY }; }, { passive: true });
  resize();
  const draw = () => {
    context.clearRect(0, 0, width, height);
    for (const point of points) {
      if (!reduceMotion) { point.x += point.vx; point.y += point.vy; }
      if (point.x < 0 || point.x > width) point.vx *= -1;
      if (point.y < 0 || point.y > height) point.vy *= -1;
      const pd = Math.hypot(point.x - pointer.x, point.y - pointer.y);
      if (pd < 145) {
        context.beginPath(); context.moveTo(point.x, point.y); context.lineTo(pointer.x, pointer.y);
        context.strokeStyle = `rgba(81,242,182,${(1 - pd / 145) * .18})`; context.stroke();
      }
    }
    for (let i = 0; i < points.length; i++) {
      const a = points[i];
      context.beginPath(); context.arc(a.x, a.y, a.r, 0, Math.PI * 2);
      context.fillStyle = "rgba(158,178,201,.42)"; context.fill();
      for (let j = i + 1; j < points.length; j++) {
        const b = points[j], d = Math.hypot(a.x - b.x, a.y - b.y);
        if (d > 110) continue;
        context.beginPath(); context.moveTo(a.x, a.y); context.lineTo(b.x, b.y);
        context.strokeStyle = `rgba(119,150,173,${(1 - d / 110) * .075})`; context.stroke();
      }
    }
    requestAnimationFrame(draw);
  };
  draw();
}

const rotatingDrafts = [
  "行，我先慢慢热身，你到了叫我。",
  "没问题，不急，老地方见。",
  "好，我先过去，到了给你发消息。"
];
let draftIndex = 0;
const draftText = $("#liveDraft");
if (draftText && !reduceMotion) setInterval(() => {
  draftIndex = (draftIndex + 1) % rotatingDrafts.length;
  draftText.animate([{ opacity: 0, transform: "translateY(5px)" }, { opacity: 1, transform: "none" }], { duration: 360 });
  draftText.textContent = rotatingDrafts[draftIndex];
}, 3200);

$$('.tone').forEach((button) => button.addEventListener("click", () => {
  $$('.tone').forEach((item) => item.classList.remove("active"));
  button.classList.add("active");
  const answer = $("#personaAnswer");
  if (!answer) return;
  answer.animate([{ opacity: 0, transform: "translateY(6px)" }, { opacity: 1, transform: "none" }], { duration: 260 });
  answer.textContent = button.dataset.answer;
  answer.style.background = button.dataset.color;
}));

$$('[data-copy]').forEach((button) => button.addEventListener("click", async () => {
  const target = document.getElementById(button.dataset.copy);
  try {
    await navigator.clipboard.writeText(target.innerText.replace(/^\$ /gm, ""));
    const original = button.textContent; button.textContent = "已复制 ✓";
    setTimeout(() => { button.textContent = original; }, 1600);
  } catch { button.textContent = "请手动复制"; }
}));
