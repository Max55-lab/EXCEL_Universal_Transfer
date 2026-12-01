<?php

namespace App\Http\Controllers;

use App\Models\AuditLog;
use App\Models\ExtensionToken;
use App\Models\ImportJob;
use App\Models\ImportJobRow;
use App\Models\Target;
use Illuminate\Http\Request;
use Illuminate\Support\Facades\Hash;

class ExtensionJobController extends Controller
{
    public function issueToken(Request $request)
    {
        $plain = bin2hex(random_bytes(32));
        ExtensionToken::create([
            'user_id' => auth()->id(),
            'token_hash' => Hash::make($plain),
            'expires_at' => now()->addHours(12),
        ]);
        return response()->json(['token' => $plain, 'expires_at' => now()->addHours(12)->toIso8601String()]);
    }

    public function syncTargetSchema(Request $request, Target $target)
    {
        $data = $request->validate([
            'target_url' => ['nullable', 'string', 'max:1000'],
            'fields' => ['required', 'array'],
        ]);
        $target->update([
            'target_url' => $data['target_url'] ?? $target->target_url,
            'target_schema_json' => $data['fields'],
        ]);
        AuditLog::create(['event' => 'target_schema_synced', 'detail' => ['fields' => count($data['fields'])]]);
        return response()->json(['synced' => true]);
    }

    public function nextBatch(Request $request, ImportJob $job)
    {
        $limit = min(max((int) $request->get('limit', 10), 1), 50);
        $rows = $job->rows()->whereIn('status', ['approved', 'running'])
            ->where('skip_row', false)->orderBy('source_row_number')->limit($limit)->get();
        foreach ($rows as $row) { $row->update(['status' => 'running']); }
        return response()->json(['job_id' => $job->id, 'rows' => $rows->map(fn($r) => [
            'row_id' => $r->id, 'source_row' => $r->source_row_number,
            'values' => $r->mapped_payload_json,
        ])]);
    }

    public function reportRowResult(Request $request, ImportJob $job, ImportJobRow $row)
    {
        $data = $request->validate(['success' => ['required', 'boolean'], 'error_message' => ['nullable', 'string', 'max:500']]);
        $row->update(['status' => $data['success'] ? 'filled' : 'failed',
                      'error_message' => $data['success'] ? null : ($data['error_message'] ?? 'Greška pri upisu.')]);
        AuditLog::create(['import_job_id' => $job->id, 'import_job_row_id' => $row->id,
                          'event' => $data['success'] ? 'row_filled' : 'row_failed']);
        return response()->json(['status' => $row->status]);
    }
}
