<?php

namespace App\Services;

use App\Models\ImportJob;
use Illuminate\Support\Facades\Http;
use Illuminate\Support\Facades\Storage;
use RuntimeException;

class UniversalMapperAiService
{
    /**
     * Čita JEDINSTVENI prompt iz prompts/universal_mapper_prompt.txt.
     * Nema dupliciranih promptova po servisima — jedan izvor istine.
     */
    public function generateMappingPlan(ImportJob $job, array $existingRecords = []): array
    {
        $target = $job->target;
        $template = $job->template;

        $rows = $job->rows->map(fn($r) => array_merge(
            ['source_row' => $r->source_row_number], $r->raw_row_json ?? []
        ))->values()->all();

        $prompt = $this->buildPrompt(
            $template?->rules_text ?? '',
            $template?->extra_instructions ?? '',
            $template?->column_aliases_json ?? [],
            $target?->target_schema_json ?? [],
            $rows,
            $existingRecords,
            $target?->driver ?? 'browser_extension',
            $target?->target_url ?? ''
        );

        $endpoint = config('services.ai_mapper.endpoint', 'https://api.openai.com/v1/chat/completions');
        $apiKey = config('services.ai_mapper.api_key');
        $model = $template?->ai_model ?: config('services.ai_mapper.model', 'gpt-4o-mini');

        if (!$apiKey) {
            throw new RuntimeException('AI_API_KEY nije postavljen. Postavi ga u .env ili koristi lokalni mapper.');
        }

        $response = Http::withToken($apiKey)->timeout(60)->post($endpoint, [
            'model' => $model,
            'temperature' => 0.1,
            'messages' => [['role' => 'user', 'content' => $prompt]],
        ]);

        if (!$response->successful()) {
            throw new RuntimeException('AI zahtjev nije uspio: ' . $response->body());
        }

        $content = trim((string) data_get($response->json(), 'choices.0.message.content', ''));
        $content = preg_replace('/^```(?:json)?\s*|\s*```$/i', '', $content);

        $decoded = json_decode($content, true);
        if (json_last_error() !== JSON_ERROR_NONE || !is_array($decoded)
            || !isset($decoded['records'], $decoded['column_mapping'], $decoded['global_notes'])) {
            throw new RuntimeException('AI nije vratio valjan JSON prema ugovoru.');
        }

        return $decoded;
    }

    public function buildPrompt(
        string $rules,
        string $extraInstructions,
        array $knownAliases,
        array $targetSchema,
        array $sourceRows,
        array $existingRecords,
        string $driver,
        string $targetUrl
    ): string {
        $path = base_path('prompts/universal_mapper_prompt.txt');
        $prompt = file_exists($path)
            ? file_get_contents($path)
            : "Vrati JSON sa column_mapping, records i global_notes.";

        return strtr($prompt, [
            '{{PRAVILA_TRANSFORMACIJE}}' => $rules ?: 'Nema posebnih pravila.',
            '{{DODATNE_UPUTE}}' => $extraInstructions ?: 'Nema dodatnih uputa.',
            '{{KNOWN_ALIASES_JSON}}' => json_encode($knownAliases, JSON_UNESCAPED_UNICODE),
            '{{TARGET_FIELDS_JSON}}' => json_encode($targetSchema, JSON_UNESCAPED_UNICODE),
            '{{EXCEL_ROWS_JSON}}' => json_encode(array_slice($sourceRows, 0, 200), JSON_UNESCAPED_UNICODE),
            '{{EXISTING_RECORDS_JSON}}' => json_encode(array_slice($existingRecords, 0, 100), JSON_UNESCAPED_UNICODE),
            '{{DRIVER}}' => $driver,
            '{{TARGET_URL}}' => $targetUrl ?: 'nema',
        ]);
    }
}
