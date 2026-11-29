import {
  createContext,
  useCallback,
  useContext,
  useMemo,
  type ReactNode,
} from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import {
  listFavorites,
  removeFavorite as removeFavoriteRequest,
  toggleFavorite as toggleFavoriteRequest,
} from "../api/favorites";
import type { Favorite, FavoriteIn } from "../types";

export const favoritesQueryKey = ["favorites"] as const;

export interface FavoritesContextValue {
  favorites: Favorite[];
  isLoading: boolean;
  isFavorite: (title: string, year?: number | null) => boolean;
  toggleFavorite: (item: FavoriteIn) => Promise<boolean>;
  removeFavorite: (id: number) => Promise<void>;
}

const EMPTY_FAVORITES: FavoritesContextValue = {
  favorites: [],
  isLoading: false,
  isFavorite: () => false,
  toggleFavorite: async () => false,
  removeFavorite: async () => {},
};

const FavoritesContext = createContext<FavoritesContextValue | null>(null);

function favoriteKey(title: string, year?: number | null): string {
  return `${title}::${year ?? "null"}`;
}

function sameFavorite(
  favorite: Favorite,
  title: string,
  year?: number | null
): boolean {
  return (
    favorite.title === title && (favorite.year ?? null) === (year ?? null)
  );
}

export function FavoritesProvider({ children }: { children: ReactNode }) {
  const queryClient = useQueryClient();
  const { data: favorites = [], isLoading } = useQuery({
    queryKey: favoritesQueryKey,
    queryFn: listFavorites,
    staleTime: 5 * 60 * 1000,
  });

  const favoriteKeys = useMemo(
    () => new Set(favorites.map((item) => favoriteKey(item.title, item.year))),
    [favorites]
  );

  const isFavorite = useCallback(
    (title: string, year?: number | null) =>
      favoriteKeys.has(favoriteKey(title, year)),
    [favoriteKeys]
  );

  const toggleFavorite = useCallback(
    async (input: FavoriteIn): Promise<boolean> => {
      const previous = queryClient.getQueryData<Favorite[]>(favoritesQueryKey) ?? [];
      const existed = previous.some((item) =>
        sameFavorite(item, input.title, input.year)
      );
      const optimistic: Favorite[] = existed
        ? previous.filter(
            (item) => !sameFavorite(item, input.title, input.year)
          )
        : [
            {
              id: -Date.now(),
              title: input.title,
              year: input.year,
              poster_url: input.poster_url,
              sources: input.sources,
              created_at: new Date().toISOString(),
            },
            ...previous,
          ];
      queryClient.setQueryData(favoritesQueryKey, optimistic);

      try {
        const result = await toggleFavoriteRequest(input);
        queryClient.setQueryData<Favorite[]>(favoritesQueryKey, (current = []) => {
          const without = current.filter(
            (item) => !sameFavorite(item, input.title, input.year)
          );
          if (!result.favorited) return without;
          return [
            {
              id: result.id ?? Date.now(),
              title: input.title,
              year: input.year,
              poster_url: input.poster_url,
              sources: input.sources,
              created_at: new Date().toISOString(),
            },
            ...without,
          ];
        });
        return result.favorited;
      } catch (error) {
        queryClient.setQueryData(favoritesQueryKey, previous);
        throw error;
      }
    },
    [queryClient]
  );

  const removeFavorite = useCallback(
    async (id: number): Promise<void> => {
      const previous = queryClient.getQueryData<Favorite[]>(favoritesQueryKey) ?? [];
      queryClient.setQueryData(
        favoritesQueryKey,
        previous.filter((item) => item.id !== id)
      );
      try {
        await removeFavoriteRequest(id);
      } catch (error) {
        queryClient.setQueryData(favoritesQueryKey, previous);
        throw error;
      }
    },
    [queryClient]
  );

  const value = useMemo<FavoritesContextValue>(
    () => ({
      favorites,
      isLoading,
      isFavorite,
      toggleFavorite,
      removeFavorite,
    }),
    [favorites, isLoading, isFavorite, toggleFavorite, removeFavorite]
  );

  return (
    <FavoritesContext.Provider value={value}>
      {children}
    </FavoritesContext.Provider>
  );
}

export function useFavorites(): FavoritesContextValue {
  return useContext(FavoritesContext) ?? EMPTY_FAVORITES;
}
