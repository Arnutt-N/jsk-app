import { render } from '@testing-library/react';
import { renderToString } from 'react-dom/server';
import { describe, expect, it, vi } from 'vitest';

import LoginPage from '../page';

vi.mock('next/navigation', () => ({ useRouter: () => ({ replace: vi.fn(), push: vi.fn() }) }));
vi.mock('@/contexts/AuthContext', () => ({
  AuthProvider: ({ children }: { children: React.ReactNode }) => <>{children}</>,
  useAuth: () => ({ login: vi.fn(), isAuthenticated: false, isLoading: false }),
}));
vi.mock('@/components/ui/Toast', () => ({ useToast: () => ({ toast: vi.fn() }) }));

const serverRendered = (): HTMLElement => {
  const container = document.createElement('div');
  container.innerHTML = renderToString(<LoginPage />);
  return container;
};
const submitOf = (root: HTMLElement) => root.querySelector<HTMLButtonElement>('button[type="submit"]');

// The browser can send a form before our scripts run. A plain form then puts
// every named field, the password too, in the address.
describe('login form', () => {
  it('cannot be sent by the browser before the page is ready', () => {
    const container = serverRendered();

    expect(submitOf(container)).toBeDisabled();
    expect(container.querySelector('form')).toHaveProperty('method', 'post');
  });

  it('can be sent once the page is ready', () => {
    const container = document.body.appendChild(serverRendered());
    render(<LoginPage />, { container, hydrate: true });

    expect(submitOf(container)).toBeEnabled();
  });
});
