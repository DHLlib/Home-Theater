import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  forceCenter,
  forceCollide,
  forceLink,
  forceManyBody,
  forceRadial,
  forceSimulation,
  type Simulation,
  type SimulationLinkDatum,
  type SimulationNodeDatum,
} from "d3-force";
import type { DiscoveryNode, DiscoverySeed } from "../../types";
import "./ConstellationGraph.css";

interface NodeDatum extends SimulationNodeDatum {
  id: number;
  title: string;
  year: number | null;
  posterUrl: string | null;
  mediaType: string | null;
  seed: boolean;
  weight: number;
  shared: string[];
  radius: number;
  targetRadius: number;
}

interface LinkDatum extends SimulationLinkDatum<NodeDatum> {
  weight: number;
}

interface HoverState {
  x: number;
  y: number;
  node: NodeDatum;
  shared: string[];
}

interface ConstellationGraphProps {
  seed: DiscoverySeed;
  nodes: DiscoveryNode[];
  onSelect: (videoId: number) => void;
  busy?: boolean;
}

interface Palette {
  accent: string;
  text: string;
  muted: string;
  border: string;
  surface: string;
  bg: string;
}

const FALLBACK_PALETTE: Palette = {
  accent: "#4ade80",
  text: "#f4f4f5",
  muted: "#a1a1aa",
  border: "rgba(255,255,255,0.14)",
  surface: "#18181b",
  bg: "#0a0a0b",
};

const TYPE_LABEL: Record<string, string> = { movie: "电影", tv: "剧集" };

function readPalette(): Palette {
  if (typeof window === "undefined") return FALLBACK_PALETTE;
  const style = getComputedStyle(document.documentElement);
  const value = (name: string) => style.getPropertyValue(name).trim();
  return {
    accent: value("--primary") || FALLBACK_PALETTE.accent,
    text: value("--text-primary") || FALLBACK_PALETTE.text,
    muted: value("--text-muted") || FALLBACK_PALETTE.muted,
    border: value("--border") || FALLBACK_PALETTE.border,
    surface: value("--bg-elevated") || FALLBACK_PALETTE.surface,
    bg: value("--bg") || FALLBACK_PALETTE.bg,
  };
}

function truncate(text: string, max: number): string {
  return text.length > max ? `${text.slice(0, max - 1)}…` : text;
}

export default function ConstellationGraph({
  seed,
  nodes,
  onSelect,
  busy = false,
}: ConstellationGraphProps) {
  const containerRef = useRef<HTMLDivElement | null>(null);
  const canvasRef = useRef<HTMLCanvasElement | null>(null);
  const simulationRef = useRef<Simulation<NodeDatum, LinkDatum> | null>(null);
  const nodesRef = useRef<NodeDatum[]>([]);
  const linksRef = useRef<LinkDatum[]>([]);
  const imagesRef = useRef(new Map<string, HTMLImageElement>());
  const hoverRef = useRef<NodeDatum | null>(null);
  const dragRef = useRef<{
    id: number;
    moved: boolean;
    offsetX: number;
    offsetY: number;
  } | null>(null);
  const drawRef = useRef<() => void>(() => {});
  const [hover, setHover] = useState<HoverState | null>(null);

  const palette = useMemo(readPalette, []);

  const ensureImage = useCallback((url: string | null) => {
    if (!url) return null;
    const cache = imagesRef.current;
    const existing = cache.get(url);
    if (existing) {
      return existing.complete && existing.naturalWidth > 0 ? existing : null;
    }
    const image = new Image();
    image.decoding = "async";
    image.onload = () => drawRef.current();
    image.onerror = () => {
      cache.delete(url);
    };
    image.src = url;
    cache.set(url, image);
    return image;
  }, []);

  // 画布与布局
  useEffect(() => {
    const container = containerRef.current;
    const canvas = canvasRef.current;
    if (!container || !canvas) return;

    let width = container.clientWidth;
    let height = container.clientHeight;
    let dpr = Math.min(window.devicePixelRatio || 1, 2);

    const resize = () => {
      width = container.clientWidth;
      height = container.clientHeight;
      dpr = Math.min(window.devicePixelRatio || 1, 2);
      canvas.width = Math.round(width * dpr);
      canvas.height = Math.round(height * dpr);
      canvas.style.width = `${width}px`;
      canvas.style.height = `${height}px`;
      const context = canvas.getContext("2d");
      if (context) context.setTransform(dpr, 0, 0, dpr, 0, 0);

      const current = simulationRef.current;
      if (current) {
        const centerX = width / 2;
        const centerY = height / 2 + 20;
        const outer = Math.min(width * 0.36, height * 0.4);
        const inner = Math.max(110, Math.min(width, height) * 0.22);
        const maxWeight = Math.max(
          0.001,
          ...nodesRef.current
            .filter((node) => !node.seed)
            .map((node) => node.weight)
        );
        for (const node of nodesRef.current) {
          node.targetRadius = node.seed
            ? 0
            : inner +
              (outer - inner) *
                (1 - Math.min(1, Math.max(0, node.weight / maxWeight)));
        }
        current.force("center", forceCenter(centerX, centerY));
        current.force(
          "radial",
          forceRadial<NodeDatum>(
            (node) => node.targetRadius,
            centerX,
            centerY
          ).strength(0.95)
        );
        const seedNode = nodesRef.current.find((item) => item.seed);
        if (seedNode) {
          seedNode.fx = centerX;
          seedNode.fy = centerY;
        }
        current.alpha(0.4).restart();
      }
      drawRef.current();
    };

    resize();
    if (typeof ResizeObserver === "undefined") return;
    const observer = new ResizeObserver(resize);
    observer.observe(container);
    return () => observer.disconnect();
  }, []);

  // 数据变化时重建力模拟
  useEffect(() => {
    const canvas = canvasRef.current;
    if (!canvas) return;
    const context = canvas.getContext("2d");
    if (!context) return;

    const width = canvas.clientWidth || 800;
    const height = canvas.clientHeight || 600;
    const maxScore = Math.max(0.001, ...nodes.map((node) => node.score));
    const outerRadius = Math.min(width * 0.36, height * 0.4);
    const innerRadius = Math.max(110, Math.min(width, height) * 0.22);
    // 相关度越高越靠近中心：最高分贴内圈，最低分放外圈
    const radiusFor = (score: number) =>
      innerRadius +
      (outerRadius - innerRadius) *
        (1 - Math.min(1, Math.max(0, score / maxScore)));

    const nodeList: NodeDatum[] = [
      {
        id: seed.id,
        title: seed.title,
        year: seed.year,
        posterUrl: seed.poster_url,
        mediaType: seed.media_type ?? null,
        seed: true,
        weight: 1,
        shared: [],
        radius: 38,
        targetRadius: 0,
        fx: width / 2,
        fy: height / 2 + 20,
      },
      ...nodes.map((node) => {
        const targetRadius = radiusFor(node.score);
        const angle = Math.random() * Math.PI * 2;
        return {
          id: node.id,
          title: node.title,
          year: node.year,
          posterUrl: node.poster_url,
          mediaType: node.media_type ?? null,
          seed: false,
          weight: node.score,
          shared: [
            ...node.shared_keywords,
            ...node.shared_genres,
            ...(node.shared_tags ?? []),
            ...(node.shared_people ?? []),
          ],
          radius: 22 + 8 * (node.score / maxScore),
          targetRadius,
          x: width / 2 + Math.cos(angle) * targetRadius,
          y: height / 2 + 20 + Math.sin(angle) * targetRadius,
        };
      }),
    ];
    const linkList: LinkDatum[] = nodes.map((node) => ({
      source: seed.id,
      target: node.id,
      weight: node.score,
    }));

    nodesRef.current = nodeList;
    linksRef.current = linkList;

    const simulation = forceSimulation<NodeDatum, LinkDatum>(nodeList)
      .force(
        "link",
        forceLink<NodeDatum, LinkDatum>(linkList)
          .id((node) => node.id)
          .distance(185)
          .strength(0.2)
      )
      .force("charge", forceManyBody<NodeDatum>().strength(-220))
      .force("center", forceCenter(width / 2, height / 2 + 20))
      .force(
        "radial",
        forceRadial<NodeDatum>(
          (node) => node.targetRadius,
          width / 2,
          height / 2 + 20
        ).strength(0.95)
      )
      .force(
        "collide",
        forceCollide<NodeDatum>().radius(
          (node) => node.radius + 20 + Math.min(34, node.title.length * 4)
        )
      )
      .stop();

    simulationRef.current = simulation;

    const draw = () => {
      const nodeListNow = nodesRef.current;
      const linkListNow = linksRef.current;
      const cw = canvas.clientWidth || width;
      const ch = canvas.clientHeight || height;
      // 每帧按当前 canvas 尺寸重设变换并整屏清除，避免窗口尺寸变化后
      // 用旧宽高 clearing 留下残影
      const scaleX = canvas.width / Math.max(cw, 1);
      const scaleY = canvas.height / Math.max(ch, 1);
      context.setTransform(scaleX, 0, 0, scaleY, 0, 0);
      context.clearRect(0, 0, cw, ch);
      // 把节点限制在画布内，避免标题被视口裁掉（力模拟仍会继续轻微推动）
      for (const item of nodeListNow) {
        if (item.seed) continue;
        const padX = item.radius + 48;
        const padTop = item.radius + 34;
        const padBottom = item.radius + 54;
        item.x = Math.min(Math.max(item.x ?? 0, padX), Math.max(padX, cw - padX));
        item.y = Math.min(
          Math.max(item.y ?? 0, padTop),
          Math.max(padTop, ch - padBottom)
        );
      }

      // 背景星尘：确定性分布，不参与交互
      context.save();
      for (let index = 0; index < 46; index += 1) {
        const x = ((index * 137.5) % 100) / 100 * cw;
        const y = ((index * 73.3) % 100) / 100 * ch;
        const alpha = 0.05 + ((index * 17) % 10) / 100;
        context.globalAlpha = alpha;
        context.fillStyle = palette.text;
        context.beginPath();
        context.arc(x, y, index % 7 === 0 ? 1.4 : 0.8, 0, Math.PI * 2);
        context.fill();
      }
      context.restore();

      const seedNode = nodeListNow.find((node) => node.seed);
      if (!seedNode) return;

      for (const link of linkListNow) {
        const target = link.target as NodeDatum;
        const hovered = hoverRef.current === target;
        const strength = Math.min(1, link.weight / 14);
        context.beginPath();
        context.moveTo(seedNode.x ?? 0, seedNode.y ?? 0);
        context.lineTo(target.x ?? 0, target.y ?? 0);
        context.strokeStyle = hovered
          ? palette.accent
          : `rgba(74, 222, 128, ${0.08 + strength * 0.22})`;
        context.lineWidth = hovered ? 1.8 : 0.8 + strength * 1.2;
        context.stroke();
      }

      for (const node of nodeListNow) {
        const x = node.x ?? 0;
        const y = node.y ?? 0;
        const isHover = hoverRef.current === node;
        const radius = node.radius * (isHover ? 1.06 : 1);

        if (node.seed) {
          context.beginPath();
          context.arc(x, y, radius + 8, 0, Math.PI * 2);
          context.strokeStyle = "rgba(74, 222, 128, 0.28)";
          context.lineWidth = 1;
          context.stroke();
        }

        context.save();
        context.beginPath();
        context.arc(x, y, radius, 0, Math.PI * 2);
        context.closePath();
        context.clip();
        const image = ensureImage(node.posterUrl);
        if (image) {
          context.drawImage(image, x - radius, y - radius, radius * 2, radius * 2);
        } else {
          context.fillStyle = node.seed ? "#123322" : palette.surface;
          context.fillRect(x - radius, y - radius, radius * 2, radius * 2);
          context.fillStyle = node.seed ? palette.accent : palette.muted;
          context.font = `600 ${Math.round(radius * 0.9)}px system-ui, sans-serif`;
          context.textAlign = "center";
          context.textBaseline = "middle";
          context.fillText(node.title.slice(0, 1), x, y);
        }
        context.restore();

        context.beginPath();
        context.arc(x, y, radius, 0, Math.PI * 2);
        context.strokeStyle = node.seed
          ? palette.accent
          : isHover
            ? palette.text
            : palette.border;
        context.lineWidth = node.seed ? 2 : isHover ? 1.6 : 1;
        context.stroke();

        const label = truncate(node.title, node.seed ? 10 : 8);
        context.font = `${node.seed ? 600 : 500} ${node.seed ? 13 : 11.5}px system-ui, sans-serif`;
        context.textAlign = "center";
        context.textBaseline = "top";
        context.fillStyle = isHover || node.seed ? palette.text : palette.muted;
        context.fillText(label, x, y + radius + 7);
        if (node.year) {
          context.font = "10.5px system-ui, sans-serif";
          context.fillStyle = palette.muted;
          context.fillText(String(node.year), x, y + radius + 23);
        }
      }
    };

    drawRef.current = draw;
    simulation.on("tick", draw);

    const reduced = window.matchMedia?.("(prefers-reduced-motion: reduce)").matches;
    if (reduced) {
      simulation.tick(160);
      draw();
    } else {
      simulation.alpha(1).restart();
    }

    return () => {
      simulation.stop();
      simulationRef.current = null;
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [seed.id, seed.title, seed.year, seed.poster_url, nodes, palette, ensureImage]);

  useEffect(() => {
    hoverRef.current = hover?.node ?? null;
    drawRef.current();
  }, [hover]);

  const locate = (event: React.PointerEvent<HTMLCanvasElement>) => {
    const canvas = canvasRef.current;
    if (!canvas) return null;
    const rect = canvas.getBoundingClientRect();
    const x = event.clientX - rect.left;
    const y = event.clientY - rect.top;
    const node = [...nodesRef.current].reverse().find((item) => {
      const dx = (item.x ?? 0) - x;
      const dy = (item.y ?? 0) - y;
      return Math.hypot(dx, dy) <= item.radius + 6;
    });
    return { x, y, node };
  };

  const handlePointerMove = (event: React.PointerEvent<HTMLCanvasElement>) => {
    const hit = locate(event);
    if (!hit) return;
    const drag = dragRef.current;
    if (drag) {
      const node = nodesRef.current.find((item) => item.id === drag.id);
      if (node) {
        const distance = Math.hypot(hit.x - (node.x ?? 0), hit.y - (node.y ?? 0));
        if (distance > 3) drag.moved = true;
        node.fx = hit.x;
        node.fy = hit.y;
        simulationRef.current?.alpha(0.4).restart();
      }
      return;
    }
    if (!hit.node) {
      if (hover) setHover(null);
      event.currentTarget.style.cursor = "default";
      return;
    }
    event.currentTarget.style.cursor = hit.node.seed ? "default" : "pointer";
    if (hover?.node.id !== hit.node.id) {
      setHover({ x: hit.x, y: hit.y, node: hit.node, shared: hit.node.shared });
    } else {
      setHover((current) =>
        current ? { ...current, x: hit.x, y: hit.y } : current
      );
    }
  };

  const handlePointerDown = (event: React.PointerEvent<HTMLCanvasElement>) => {
    const hit = locate(event);
    if (!hit?.node || hit.node.seed) return;
    event.currentTarget.setPointerCapture(event.pointerId);
    dragRef.current = {
      id: hit.node.id,
      moved: false,
      offsetX: hit.x - (hit.node.x ?? 0),
      offsetY: hit.y - (hit.node.y ?? 0),
    };
    hit.node.fx = hit.node.x;
    hit.node.fy = hit.node.y;
    simulationRef.current?.alphaTarget(0.2).restart();
  };

  const handlePointerUp = (event: React.PointerEvent<HTMLCanvasElement>) => {
    const drag = dragRef.current;
    dragRef.current = null;
    if (!drag) return;
    const node = nodesRef.current.find((item) => item.id === drag.id);
    if (node) {
      node.fx = null;
      node.fy = null;
    }
    simulationRef.current?.alphaTarget(0).restart();
    if (!drag.moved && !node?.seed) {
      onSelect(drag.id);
    }
    event.currentTarget.releasePointerCapture?.(event.pointerId);
  };

  const handlePointerLeave = () => {
    if (!dragRef.current) setHover(null);
  };

  return (
    <div className="constellation" ref={containerRef}>
      <canvas
        ref={canvasRef}
        className="constellation-canvas"
        role="img"
        aria-label={`${seed.title} 的相关作品星座图，共 ${nodes.length} 个节点`}
        onPointerMove={handlePointerMove}
        onPointerDown={handlePointerDown}
        onPointerUp={handlePointerUp}
        onPointerLeave={handlePointerLeave}
      />
      {busy && <div className="constellation-busy">正在寻找相关作品…</div>}
      {hover && (
        <div
          className="constellation-tip"
          style={{
            left: Math.min(hover.x + 16, (containerRef.current?.clientWidth ?? 0) - 240),
            top: hover.y + 18,
          }}
        >
          <strong>{hover.node.title}</strong>
          <span>
            {[hover.node.year, TYPE_LABEL[hover.node.mediaType ?? ""]]
              .filter(Boolean)
              .join(" · ")}
          </span>
          {hover.shared.length > 0 && (
            <p>{hover.shared.slice(0, 4).join(" · ")}</p>
          )}
          {!hover.node.seed && <em>点击查看它的关联</em>}
        </div>
      )}
    </div>
  );
}
