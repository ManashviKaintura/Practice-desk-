"use client";
import Link from "next/link";
import { useRouter } from "next/navigation";
import { useState } from "react";
import { api, setSession } from "@/lib/api";
import { Err } from "@/components/ui";

export default function Signup() {
  const r = useRouter();
  const [f, setF] = useState({ firm_name: "", name: "", email: "", password: "" });
  const [err, setErr] = useState<string | null>(null);
  const set = (k: string) => (e: React.ChangeEvent<HTMLInputElement>) => setF({ ...f, [k]: e.target.value });
  const submit = async (e: React.FormEvent) => {
    e.preventDefault(); setErr(null);
    try { const j = await api("/auth/signup", { body: f }); setSession(j.token, j.user); r.push("/dashboard"); }
    catch (x: any) { setErr(x.message); }
  };
  return (
    <div className="mx-auto mt-16 w-[420px] max-w-[92vw]">
      <h1 className="mb-1 text-center text-2xl font-bold">Create a firm account</h1>
      <p className="mb-6 text-center text-muted">You become the owner. You can add accountants and client users afterwards.</p>
      <form onSubmit={submit} className="panel space-y-4 p-6">
        <label className="block text-sm font-medium">Firm name<input className="input mt-1 w-full py-2 font-normal" required value={f.firm_name} onChange={set("firm_name")} /></label>
        <label className="block text-sm font-medium">Your name<input className="input mt-1 w-full py-2 font-normal" required value={f.name} onChange={set("name")} /></label>
        <label className="block text-sm font-medium">Email<input className="input mt-1 w-full py-2 font-normal" type="email" required value={f.email} onChange={set("email")} /></label>
        <label className="block text-sm font-medium">Password (8+ characters)<input className="input mt-1 w-full py-2 font-normal" type="password" minLength={8} required value={f.password} onChange={set("password")} /></label>
        <Err msg={err} />
        <button className="btn btn-primary w-full py-2">Create account</button>
      </form>
      <p className="mt-4 text-center text-sm text-muted">Already registered? <Link className="link" href="/login">Sign in</Link></p>
    </div>
  );
}
