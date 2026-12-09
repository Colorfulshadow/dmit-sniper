import { useEffect } from 'react';
import { BrowserRouter, Navigate, Route, Routes } from 'react-router-dom';
import { useQuery, useQueryClient } from '@tanstack/react-query';
import { api, onUnauthorized } from '@/api/client';
import { SseSyncProvider } from '@/hooks/useSseSync';
import { AppShell } from '@/components/layout/AppShell';
import { LoginPage } from '@/pages/LoginPage';
import { SpecialPidsPage } from '@/pages/SpecialPidsPage';
import { WatchingPage } from '@/pages/WatchingPage';
import { RulesPage } from '@/pages/RulesPage';
import { OrdersPage } from '@/pages/OrdersPage';
import { EventsPage } from '@/pages/EventsPage';
import { SettingsPage } from '@/pages/SettingsPage';
import { Skeleton } from '@/components/ui/Primitives';

export function App() {
  const queryClient = useQueryClient();

  const authQuery = useQuery({
    queryKey: ['auth', 'me'],
    queryFn: api.getMe,
    retry: false,
    staleTime: 60000,
  });

  useEffect(() => {
    return onUnauthorized(() => {
      queryClient.setQueryData(['auth', 'me'], {
        authenticated: false,
        username: '',
      });
    });
  }, [queryClient]);

  if (authQuery.isLoading) {
    return (
      <div className="min-h-screen bg-bg flex items-center justify-center p-6">
        <div className="w-full max-w-md space-y-3">
          <Skeleton className="h-10 w-48 mx-auto" />
          <Skeleton className="h-32 w-full rounded-xl" />
        </div>
      </div>
    );
  }

  const isAuthenticated = Boolean(authQuery.data?.authenticated);

  if (!isAuthenticated) {
    return (
      <LoginPage
        onSuccess={() => {
          void queryClient.invalidateQueries({ queryKey: ['auth', 'me'] });
        }}
      />
    );
  }

  return (
    <BrowserRouter>
      <SseSyncProvider enabled={isAuthenticated}>
        <AppShell
          username={authQuery.data?.username || 'admin'}
          onLoggedOut={() => {
            queryClient.clear();
            queryClient.setQueryData(['auth', 'me'], {
              authenticated: false,
              username: '',
            });
          }}
        >
          <Routes>
            <Route path="/" element={<SpecialPidsPage />} />
            <Route path="/watching" element={<WatchingPage />} />
            <Route path="/rules" element={<RulesPage />} />
            <Route path="/orders" element={<OrdersPage />} />
            <Route path="/events" element={<EventsPage />} />
            <Route path="/settings" element={<SettingsPage />} />
            <Route path="*" element={<Navigate to="/" replace />} />
          </Routes>
        </AppShell>
      </SseSyncProvider>
    </BrowserRouter>
  );
}
