import { createBrowserRouter, Navigate } from "react-router-dom";
import { lazy } from "react";
import Layout from "../components/Layout";
import Home from "../pages/Home";

const Search = lazy(() => import("../pages/Search"));
const Detail = lazy(() => import("../pages/Detail"));
const Player = lazy(() => import("../pages/Player"));
const Downloads = lazy(() => import("../pages/Downloads"));
const Favorites = lazy(() => import("../pages/Favorites"));
const Progress = lazy(() => import("../pages/Progress"));
const Ops = lazy(() => import("../pages/Ops"));
const Explore = lazy(() => import("../pages/Explore"));
const Settings = lazy(() => import("../pages/Settings"));

export const router = createBrowserRouter([
  {
    path: "/",
    element: <Layout />,
    children: [
      { index: true, element: <Home /> },
      { path: "search", element: <Search /> },
      { path: "detail", element: <Detail /> },
      { path: "player", element: <Player /> },
      { path: "downloads", element: <Downloads /> },
      { path: "favorites", element: <Favorites /> },
      { path: "progress", element: <Progress /> },
      { path: "ops", element: <Ops /> },
      { path: "explore", element: <Explore /> },
      { path: "dashboard", element: <Navigate to="/ops" replace /> },
      { path: "settings", element: <Settings /> },
    ],
  },
]);
