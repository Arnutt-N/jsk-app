import { render } from '@testing-library/react';
import { renderToString } from 'react-dom/server';
import { describe, expect, it, vi } from 'vitest';

import LoginPage from '../login/page';
import RegisterPage from '../register/page';

vi.mock('next/navigation', () => ({ useRouter: () => ({ replace: vi.fn(), push: vi.fn() }) }));
vi.mock('@/contexts/AuthContext', () => ({
  AuthProvider: ({ children }: { children: React.ReactNode }) => <>{children}</>,
  useAuth: () => ({ login: vi.fn(), isAuthenticated: false, isLoading: false }),
}));
vi.mock('@/components/ui/Toast', () => ({ useToast: () => ({ toast: vi.fn() }) }));

const serverRendered = (Page: React.ComponentType): HTMLElement => {
  const container = document.createElement('div');
  container.innerHTML = renderToString(<Page />);
  return container;
};
const submitOf = (root: HTMLElement) => root.querySelector<HTMLButtonElement>('button[type="submit"]');

// The browser can send a form before our scripts run. A plain form then puts
// every named field, the password too, in the address.
describe.each([
  ['login', LoginPage],
  ['register', RegisterPage],
])('%s form', (_name, Page) => {
  it('cannot be sent by the browser before the page is ready', () => {
    const container = serverRendered(Page);

    expect(submitOf(container)).toBeDisabled();
    expect(container.querySelector('form')).toHaveProperty('method', 'post');
  });

  it('can be sent once the page is ready', () => {
    const container = document.body.appendChild(serverRendered(Page));
    render(<Page />, { container, hydrate: true });

    expect(submitOf(container)).toBeEnabled();
  });
});
