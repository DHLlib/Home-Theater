import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { Link, NavLink, Outlet, useLocation, useNavigate, useSearchParams } from "react-router-dom";
import { AnimatePresence, motion } from "framer-motion";
import DetailModalHost from "./DetailModalHost";
import { useTheme } from "../lib/theme";
import { useAutoHideNav } from "../hooks/useAutoHideNav";
import { useSystemCategoriesQuery } from "../hooks/useCategories";
import { ThemeIcon, SearchIcon, DownloadIcon, SettingsIcon, ClapperIcon, CloseIcon } from "./icons";

function ThemeToggle() {
  const { theme, setTheme } = useTheme();
  return (
    <button
      type="button"
      className="nav-icon-btn"
      title={theme === "cinema" ? "切换为浅色主题" : "切换为深色主题"}
      onClick={() => setTheme(theme === "cinema" ? "light" : "cinema")}
      aria-label="切换主题"
    >
      <ThemeIcon size={18} />
    </button>
  );
}

const PRIMARY_LINKS = [{ to: "/", label: "首页", end: true }];
const SECONDARY_LINKS = [
  { to: "/explore", label: "探索" },
  { to: "/favorites", label: "收藏" },
  { to: "/progress", label: "最近" },
  { to: "/ops", label: "运维" },
];

/** 顶级分类：点击进入分类筛选页，悬停展开子分类。 */
function NavCategories() {
  const { data: tree = [] } = useSystemCategoriesQuery();
  const [searchParams] = useSearchParams();
  const navigate = useNavigate();
  const activeCategory = searchParams.get("category");
  const [open, setOpen] = useState<string | null>(null);
  const closeTimer = useRef<ReturnType<typeof setTimeout> | null>(null);

  const groups = useMemo(
    () => tree.filter((parent) => parent.enabled !== false),
    [tree]
  );

  useEffect(() => {
    return () => {
      if (closeTimer.current) clearTimeout(closeTimer.current);
    };
  }, []);

  const openGroup = useCallback((name: string) => {
    if (closeTimer.current) {
      clearTimeout(closeTimer.current);
      closeTimer.current = null;
    }
    setOpen(name);
  }, []);

  const scheduleClose = useCallback(() => {
    if (closeTimer.current) clearTimeout(closeTimer.current);
    closeTimer.current = setTimeout(() => setOpen(null), 120);
  }, []);

  if (groups.length === 0) return null;

  return (
    <div className="nav-categories" aria-label="分类导航">
      {groups.map((group) => {
        const children = group.children.filter((child) => child.enabled !== false);
        const isActive =
          activeCategory === group.name ||
          children.some((child) => child.name === activeCategory);
        const isOpen = open === group.name;
        return (
          <div
            key={group.id}
            className="nav-category"
            onMouseEnter={() => {
              if (children.length > 0) openGroup(group.name);
            }}
            onMouseLeave={scheduleClose}
          >
            <button
              type="button"
              className={`nav-link${isActive ? " is-active" : ""}`}
              aria-haspopup={children.length > 0 ? "menu" : undefined}
              aria-expanded={children.length > 0 ? isOpen : undefined}
              aria-current={isActive ? "page" : undefined}
              onClick={() => {
                navigate(`/?category=${encodeURIComponent(group.name)}`);
                setOpen(null);
              }}
              onKeyDown={(event) => {
                if (event.key === "Escape") setOpen(null);
              }}
            >
              {group.name}
            </button>
            {isOpen && children.length > 0 && (
              <div
                className="nav-category-menu"
                role="menu"
                aria-label={`${group.name}子分类`}
                onMouseEnter={() => openGroup(group.name)}
                onMouseLeave={scheduleClose}
              >
                {children.map((child) => (
                  <button
                    key={child.id}
                    type="button"
                    role="menuitem"
                    className={`nav-category-item${
                      activeCategory === child.name ? " is-active" : ""
                    }`}
                    onClick={() => {
                      navigate(`/?category=${encodeURIComponent(child.name)}`);
                      setOpen(null);
                    }}
                  >
                    {child.name}
                  </button>
                ))}
              </div>
            )}
          </div>
        );
      })}
    </div>
  );
}

const pageVariants = {
  initial: { opacity: 0 },
  animate: { opacity: 1 },
  exit: { opacity: 0 },
};

const pageTransition = {
  duration: 0.2,
};

export default function DesktopLayout() {
  const navigate = useNavigate();
  const location = useLocation();
  const [searchParams] = useSearchParams();
  const isNavVisible = useAutoHideNav();
  const searchInputRef = useRef<HTMLInputElement>(null);

  const [query, setQuery] = useState(searchParams.get("wd") || "");

  // 播放页是沉浸式表面：不挂全站顶栏，避免 62px 的导航吃掉画面
  const isPlayer = location.pathname.startsWith("/player");

  useEffect(() => {
    setQuery(searchParams.get("wd") || "");
  }, [searchParams]);

  // ⌘K / Ctrl+K：把焦点交给顶栏搜索，避免先找输入框
  useEffect(() => {
    const onKeyDown = (event: KeyboardEvent) => {
      if ((event.metaKey || event.ctrlKey) && event.key.toLowerCase() === "k") {
        event.preventDefault();
        searchInputRef.current?.focus();
      }
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, []);

  const handleSearch = (e: React.FormEvent) => {
    e.preventDefault();
    const q = query.trim();
    const next = new URLSearchParams(searchParams);
    if (!q) {
      next.delete("wd");
    } else {
      next.set("wd", q);
    }
    navigate(`/?${next.toString()}`);
  };

  return (
    <div>
      {!isPlayer && (
        <nav
          className={`top-nav${isNavVisible ? "" : " hidden"}`}
          aria-label="顶部导航"
        >
          <div className="top-nav-left">
            <Link to="/" className="nav-brand" aria-label="Home Theater 首页">
              <span className="nav-brand-mark" aria-hidden="true">
                <ClapperIcon size={19} />
              </span>
              <span className="nav-brand-name">
                <span>HOME</span>
                <span className="nav-brand-accent">THEATER</span>
              </span>
            </Link>

            <div className="nav-links">
              {PRIMARY_LINKS.map((l) => (
                <NavLink
                  key={l.to}
                  to={l.to}
                  end={l.end}
                  className={({ isActive }) =>
                    `nav-link${isActive ? " is-active" : ""}`
                  }
                >
                  {l.label}
                </NavLink>
              ))}
            </div>

            <NavCategories />

            <span className="nav-divider" aria-hidden="true" />

            <div className="nav-links">
              {SECONDARY_LINKS.map((l) => (
                <NavLink
                  key={l.to}
                  to={l.to}
                  className={({ isActive }) =>
                    `nav-link${isActive ? " is-active" : ""}`
                  }
                >
                  {l.label}
                </NavLink>
              ))}
            </div>
          </div>

          <div className="top-nav-right">
            <form onSubmit={handleSearch} className="nav-search" role="search">
              <span className="nav-search-icon" aria-hidden="true">
                <SearchIcon size={15} />
              </span>
              <input
                ref={searchInputRef}
                type="search"
                value={query}
                onChange={(e) => setQuery(e.target.value)}
                placeholder="搜索片名、演员..."
                aria-label="搜索"
                className="nav-search-input"
              />
              {query ? (
                <button
                  type="button"
                  className="nav-search-clear"
                  aria-label="清除搜索"
                  onClick={() => {
                    setQuery("");
                    searchInputRef.current?.focus();
                  }}
                >
                  <CloseIcon size={12} />
                </button>
              ) : (
                <kbd className="nav-search-kbd" aria-hidden="true">
                  ⌘K
                </kbd>
              )}
            </form>

            <NavLink
              to="/downloads"
              className={({ isActive }) =>
                `nav-icon-btn${isActive ? " is-active" : ""}`
              }
              title="下载"
              aria-label="下载"
            >
              <DownloadIcon size={18} />
            </NavLink>
            <NavLink
              to="/settings"
              className={({ isActive }) =>
                `nav-icon-btn${isActive ? " is-active" : ""}`
              }
              title="设置"
              aria-label="设置"
            >
              <SettingsIcon size={18} />
            </NavLink>
            <ThemeToggle />
            <span className="nav-avatar" title="Home Theater" aria-hidden="true">
              HT
            </span>
          </div>
        </nav>
      )}

      <main className={isPlayer ? "main-immersive" : undefined}>
        <AnimatePresence mode="wait">
          <motion.div
            key={location.pathname}
            variants={pageVariants}
            initial="initial"
            animate="animate"
            exit="exit"
            transition={pageTransition}
          >
            <Outlet />
          </motion.div>
        </AnimatePresence>
      </main>

      <DetailModalHost />
    </div>
  );
}
