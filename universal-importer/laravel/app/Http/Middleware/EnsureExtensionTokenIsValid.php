<?php

namespace App\Http\Middleware;

use App\Models\ExtensionToken;
use Closure;
use Illuminate\Http\Request;
use Illuminate\Support\Facades\Hash;

class EnsureExtensionTokenIsValid
{
    public function handle(Request $request, Closure $next)
    {
        $header = $request->header('Authorization', '');
        $token = str_starts_with(strtolower($header), 'bearer ') ? substr($header, 7) : $header;

        $valid = ExtensionToken::query()
            ->where('expires_at', '>', now())
            ->get()
            ->first(fn($t) => Hash::check($token, $t->token_hash));

        if (!$valid) {
            return response()->json(['error' => 'Nevažeći ili istekao token ekstenzije.'], 401);
        }
        $valid->update(['last_seen_at' => now()]);
        return $next($request);
    }
}
