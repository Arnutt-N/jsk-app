'use client';

import React, { useState } from 'react';
import { KeyRound } from 'lucide-react';
import { Alert } from '@/components/ui/Alert';
import { Button } from '@/components/ui/Button';
import { Card, CardContent } from '@/components/ui/Card';
import { Input } from '@/components/ui/Input';
import { Label } from '@/components/ui/Label';
import { PasswordStrengthMeter } from '@/components/ui/PasswordStrengthMeter';
import { useToast } from '@/components/ui/Toast';
import { useAuth } from '@/contexts/AuthContext';
import { apiFetch } from '@/lib/api-error';
import PageHeader from '../components/PageHeader';

const MIN_PASSWORD_LENGTH = 8;
// The server's limit is in bytes, and a Thai letter takes three.
const MAX_PASSWORD_BYTES = 72;

function findProblem(current: string, next: string, confirm: string): string {
  if (!current) return 'กรุณากรอกรหัสผ่านปัจจุบัน';
  if (next.length < MIN_PASSWORD_LENGTH) return `รหัสผ่านใหม่ต้องมีอย่างน้อย ${MIN_PASSWORD_LENGTH} ตัวอักษร`;
  if (new TextEncoder().encode(next).length > MAX_PASSWORD_BYTES) {
    return 'รหัสผ่านใหม่ยาวเกินไป (ภาษาไทยไม่เกิน 24 ตัวอักษร ภาษาอังกฤษไม่เกิน 72)';
  }
  if (next !== confirm) return 'รหัสผ่านใหม่ทั้งสองช่องไม่ตรงกัน';
  return '';
}

export default function ChangePasswordPage() {
  const { logout } = useAuth();
  const { toast } = useToast();
  const [current, setCurrent] = useState('');
  const [next, setNext] = useState('');
  const [confirm, setConfirm] = useState('');
  const [error, setError] = useState('');
  const [submitting, setSubmitting] = useState(false);

  const handleSubmit = async (e: React.FormEvent) => {
    e.preventDefault();
    const problem = findProblem(current, next, confirm);
    setError(problem);
    if (problem) return;

    setSubmitting(true);
    const result = await apiFetch('/auth/change-password', {
      method: 'POST',
      body: JSON.stringify({ current_password: current, new_password: next }),
    });
    setSubmitting(false);
    if (!result.ok) {
      setError(result.message);
      return;
    }
    toast({ title: 'เปลี่ยนรหัสผ่านแล้ว', description: 'กรุณาเข้าสู่ระบบด้วยรหัสผ่านใหม่', variant: 'success' });
    // The server has already ended every session of this account.
    logout();
  };

  return (
    <div className="max-w-xl mx-auto thai-text space-y-6 animate-fade-in-up">
      <PageHeader title="เปลี่ยนรหัสผ่านของฉัน" />
      <Card>
        <CardContent className="pt-6">
          <form onSubmit={handleSubmit} className="space-y-4" noValidate>
            <p className="text-sm text-text-secondary">
              เมื่อเปลี่ยนแล้ว ทุกอุปกรณ์ที่ใช้บัญชีนี้จะออกจากระบบ และต้องเข้าสู่ระบบด้วยรหัสผ่านใหม่
            </p>
            <div className="space-y-2">
              <Label htmlFor="current-password">
                รหัสผ่านปัจจุบัน <span className="text-danger">*</span>
              </Label>
              <Input
                id="current-password"
                type="password"
                value={current}
                onChange={(e) => setCurrent(e.target.value)}
                required
                autoComplete="current-password"
              />
            </div>
            <div className="space-y-2">
              <Label htmlFor="new-password">
                รหัสผ่านใหม่ <span className="text-danger">*</span>
              </Label>
              <Input
                id="new-password"
                type="password"
                placeholder={`อย่างน้อย ${MIN_PASSWORD_LENGTH} ตัวอักษร`}
                value={next}
                onChange={(e) => setNext(e.target.value)}
                required
                autoComplete="new-password"
              />
              {next && <PasswordStrengthMeter password={next} />}
            </div>
            <div className="space-y-2">
              <Label htmlFor="confirm-password">
                ยืนยันรหัสผ่านใหม่ <span className="text-danger">*</span>
              </Label>
              <Input
                id="confirm-password"
                type="password"
                placeholder="พิมพ์รหัสผ่านใหม่อีกครั้ง"
                value={confirm}
                onChange={(e) => setConfirm(e.target.value)}
                required
                autoComplete="new-password"
              />
            </div>
            {error && (
              <Alert variant="danger" className="rounded-xl">
                <span className="text-sm font-semibold">{error}</span>
              </Alert>
            )}
            <Button type="submit" variant="primary" size="lg" className="w-full" isLoading={submitting} loadingText="กำลังบันทึก">
              <KeyRound className="w-4 h-4 mr-2" />
              เปลี่ยนรหัสผ่าน
            </Button>
          </form>
        </CardContent>
      </Card>
    </div>
  );
}
