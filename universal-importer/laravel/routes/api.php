<?php

use App\Http\Controllers\ExtensionJobController;
use App\Http\Controllers\ImportJobController;
use App\Http\Controllers\TargetController;
use Illuminate\Support\Facades\Route;

/*
|--------------------------------------------------------------------------
| API rute — Laravel je jedini izvor istine i orkestrator
|--------------------------------------------------------------------------
*/

Route::middleware('auth:sanctum')->group(function () {
    // Upload / AI / pregled / izvršavanje
    Route::post('/imports', [ImportJobController::class, 'upload']);
    Route::post('/imports/{job}/analyze', [ImportJobController::class, 'analyze']);
    Route::post('/imports/{job}/apply-plan', [ImportJobController::class, 'applyAiPlan']);
    Route::get('/imports/{job}', [ImportJobController::class, 'show']);
    Route::post('/imports/{job}/rows/bulk', [ImportJobController::class, 'bulkUpdateRows']);
    Route::post('/imports/{job}/execute', [ImportJobController::class, 'execute']);
    Route::post('/imports/{job}/retry-failed', [ImportJobController::class, 'retryFailed']);
    Route::get('/imports/{job}/export', [ImportJobController::class, 'export']);

    // Ciljevi i health check
    Route::apiResource('targets', TargetController::class);
    Route::post('/targets/{target}/test', [TargetController::class, 'test']);

    // Token za browser ekstenziju
    Route::post('/extension/token', [ExtensionJobController::class, 'issueToken']);
});

// Rute koje zove browser ekstenzija (zaštićene vlastitim tokenom)
Route::prefix('v1/extension')->middleware('extension.token')->group(function () {
    Route::post('/targets/{target}/schema', [ExtensionJobController::class, 'syncTargetSchema']);
    Route::get('/jobs/{job}/next-batch', [ExtensionJobController::class, 'nextBatch']);
    Route::post('/jobs/{job}/rows/{row}/result', [ExtensionJobController::class, 'reportRowResult']);
});
