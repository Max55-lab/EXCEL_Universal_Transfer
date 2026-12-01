<?php

namespace App\Http\Controllers;

use App\Models\AuditLog;
use App\Models\ImportJob;
use App\Models\ImportJobRow;
use App\Services\UniversalMapperAiService;
use Illuminate\Http\Request;
use Illuminate\Support\Facades\Http;
use Maatwebsite\Excel\Facades\Excel;

class ImportJobController extends Controller
{
    public function upload(Request $request)
    {
        $data = $request->validate([
            'target_id' => ['nullable', 'exists:targets,id'],
            'template_id' => ['nullable', 'exists:templates,id'],
            'file' => ['required', 'file', 'max:20480'],
        ]);

        $sheets = Excel::toArray([], $request->file('file'));
        $firstSheet = $sheets[0] ?? [];
        $headerIndex = null;
        foreach (array_slice($firstSheet, 0, 20) as $i => $row) {
            if (count(array_filter($row, fn($c) => $c !== null && $c !== '')) >= 2) { $headerIndex = $i; break; }
        }
        if ($headerIndex === null) {
            return response()->json(['error' => 'Nije pronađen zaglavlje tablice.'], 422);
        }

        $headers = array_map(fn($c, $i) => $c ?: "stupac_".($i+1), $firstSheet[$headerIndex], array_keys($firstSheet[$headerIndex]));
        $job = ImportJob::create([
            'user_id' => auth()->id(),
            'target_id' => $data['target_id'] ?? null,
            'template_id' => $data['template_id'] ?? null,
            'source_filename' => $request->file('file')->getClientOriginalName(),
            'status' => 'uploaded',
        ]);

        $counter = 0;
        foreach (array_slice($firstSheet, $headerIndex + 1) as $row) {
            if (count(array_filter($row, fn($c) => $c !== null && $c !== '')) === 0) continue;
            $raw = [];
            foreach ($headers as $i => $header) { $raw[$header] = $row[$i] ?? null; }
            $counter++;
            ImportJobRow::create([
                'import_job_id' => $job->id,
                'source_row_number' => $counter,
                'raw_row_json' => array_filter($raw, fn($v) => $v !== null && $v !== ''),
                'status' => 'pending',
            ]);
        }

        AuditLog::create(['user_id' => auth()->id(), 'import_job_id' => $job->id, 'event' => 'uploaded',
                          'detail' => ['rows' => $counter]]);
        return response()->json(['job_id' => $job->id, 'rows' => $counter], 201);
    }

    public function analyze(Request $request, ImportJob $job, UniversalMapperAiService $ai)
    {
        $job->update(['status' => 'mapping']);
        $plan = $ai->generateMappingPlan($job, $request->input('existing_records', []));
        $this->applyPlan($job, $plan);
        $job->update(['status' => 'review']);
        return response()->json(['source' => 'ai', 'plan' => $plan]);
    }

    public function applyAiPlan(Request $request, ImportJob $job)
    {
        $plan = $request->validate(['column_mapping' => ['nullable','array'], 'records' => ['required','array']]);
        $this->applyPlan($job, $plan);
        return response()->json(['ok' => true]);
    }

    private function applyPlan(ImportJob $job, array $plan): void
    {
        $byRow = collect($plan['records'] ?? [])->keyBy('source_row');
        $job->update(['column_mapping_json' => $plan['column_mapping'] ?? []]);

        foreach ($job->rows as $row) {
            $ai = $byRow->get($row->source_row_number);
            if (!$ai) continue;
            $skip = (bool) ($ai['skip_row'] ?? false);
            $review = (bool) ($ai['needs_review'] ?? false) || ($ai['confidence'] ?? 'high') === 'low';
            $row->update([
                'mapped_payload_json' => $ai['fields_to_fill'] ?? [],
                'skipped_fields_json' => $ai['skipped_fields'] ?? [],
                'matched_target_id' => $ai['matched_target_id'] ?? null,
                'skip_row' => $skip,
                'already_exists' => (bool) ($ai['already_exists'] ?? false),
                'needs_review' => $review,
                'confidence' => $ai['confidence'] ?? 'high',
                'anomaly_warning' => $ai['anomaly_warning'] ?? null,
                'reason' => $ai['reason'] ?? null,
                'status' => $skip ? 'skipped' : ($review ? 'needs_review' : 'approved'),
            ]);
        }
        AuditLog::create(['user_id' => auth()->id(), 'import_job_id' => $job->id,
                          'event' => 'ai_plan_applied', 'detail' => ['records' => count($plan['records'] ?? [])]]);
    }

    public function bulkUpdateRows(Request $request, ImportJob $job)
    {
        $data = $request->validate([
            'row_ids' => ['required','array','min:1'],
            'action' => ['required','in:approve,skip,set_field,reset'],
            'field' => ['nullable','string'],
            'value' => ['nullable'],
            'override_note' => ['nullable','string','max:500'],
        ]);

        foreach ($job->rows()->whereIn('id', $data['row_ids'])->get() as $row) {
            $payload = $row->mapped_payload_json ?? [];
            if ($data['action'] === 'set_field' && !empty($data['field'])) {
                $payload[$data['field']] = $data['value'];
            }
            $status = match ($data['action']) {
                'approve' => 'approved', 'skip' => 'skipped', 'reset' => 'pending', default => 'approved',
            };
            $row->update([
                'mapped_payload_json' => $payload,
                'status' => $status,
                'skip_row' => $data['action'] === 'skip',
                'needs_review' => false,
                'override_note' => $data['override_note'] ?? $row->override_note,
            ]);
        }
        AuditLog::create(['user_id' => auth()->id(), 'import_job_id' => $job->id,
                          'event' => 'bulk_row_action', 'detail' => $data]);
        return response()->json(['updated' => count($data['row_ids'])]);
    }

    public function execute(Request $request, ImportJob $job)
    {
        $driver = $job->target?->driver ?? 'api';
        $job->update(['status' => 'running']);

        $rows = $job->rows()->where('status', 'approved')->where('skip_row', false)
                     ->orderBy('source_row_number')->get();

        foreach ($rows as $row) {
            usleep(150_000);
            if ($driver === 'browser_extension') continue; // ekstenzija dovršava

            $ok = true; $error = null;
            if ($driver === 'api') {
                $response = Http::withToken($job->target->decrypted_api_key ?? '')
                    ->timeout(15)
                    ->post($job->target->target_url, $row->mapped_payload_json ?? []);
                $ok = $response->successful();
                $error = $ok ? null : 'HTTP ' . $response->status();
            }
            $row->update(['status' => $ok ? 'filled' : 'failed', 'error_message' => $error]);
            AuditLog::create(['user_id' => auth()->id(), 'import_job_id' => $job->id,
                              'import_job_row_id' => $row->id, 'event' => $ok ? 'row_filled' : 'row_failed',
                              'detail' => ['error' => $error]]);
        }

        $counts = $job->rows()->selectRaw('status, COUNT(*) as c')->groupBy('status')->pluck('c', 'status')->all();
        $job->update(['status' => $driver === 'browser_extension' ? 'running' : 'completed', 'summary_json' => $counts]);
        return response()->json(['counts' => $counts]);
    }

    public function retryFailed(ImportJob $job)
    {
        $rows = $job->rows()->where('status', 'failed')->get();
        foreach ($rows as $row) { $row->update(['status' => 'approved', 'error_message' => null]); }
        return $this->execute(request(), $job);
    }

    public function show(ImportJob $job)
    {
        return response()->json($job->load(['target', 'template', 'rows', 'audits']));
    }

    public function export(ImportJob $job)
    {
        $handle = fopen('php://output', 'w');
        header('Content-Type: text/csv; charset=utf-8');
        header('Content-Disposition: attachment; filename="import_'.$job->id.'.csv"');
        fwrite($handle, "\xEF\xBB\xBF");
        fputcsv($handle, ['source_row','status','confidence','reason','error_message','values'], ';');
        foreach ($job->rows as $row) {
            fputcsv($handle, [$row->source_row_number, $row->status, $row->confidence,
                              $row->reason, $row->error_message, json_encode($row->mapped_payload_json ?? [], JSON_UNESCAPED_UNICODE)], ';');
        }
        fclose($handle);
    }
}
